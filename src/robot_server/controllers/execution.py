"""Execution WebSocket controller."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import logging
import threading
from typing import Any
from uuid import uuid4

from ...application.saved_tasks import TaskRequestContext, TaskServiceError

from ...domain.models import (
    ActionDefinition,
    LoopBlock,
    ParallelBlock,
    SequenceEntry,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
    sequence_entry_from_dict,
)
from ...devices import StopMode
from ...execution import (
    ExecutionEvent,
    ExecutionEventType,
    ExecutionState,
    ExecutionStateError,
)
from ..protocol import CURRENT_WEBSOCKET_REQUEST, WebSocketRequest
from .base import WebSocketHandlerHost

logger = logging.getLogger(__name__)


class ExecutionWebSocketHandler:
    def __init__(self, server: WebSocketHandlerHost) -> None:
        self._server = server

    async def _handle_execute(self, websocket: Any, data: WebSocketRequest) -> None:
        """
        执行动作序列
        请求: {"action": "execute", "sequence": [...]}
        如果 sequence 省略，则执行当前编排的序列
        """
        if self._server._services.execution.snapshot().active:
            await websocket.send(
                self._server._json_msg(
                    {"event": "error", "message": "已有序列正在执行，请先停止"}
                )
            )
            return

        raw_sequence = data.get("sequence")
        if raw_sequence:
            # 前端传入了序列数据
            try:
                sequence = self._parse_sequence(raw_sequence)
            except Exception as e:
                await websocket.send(
                    self._server._json_msg(
                        {"event": "error", "message": f"序列解析失败: {str(e)}"}
                    )
                )
                return
        else:
            # 执行当前编排的序列
            sequence = list(self._server._services.composition.sequence_entries())

        if not sequence:
            await websocket.send(
                self._server._json_msg(
                    {"event": "error", "message": "序列为空，请先添加动作"}
                )
            )
            return

        for entry in sequence:
            _reset_entry(entry)
        total_steps = sum(_expanded_step_count(entry) for entry in sequence)

        await self._submit_execution(
            websocket,
            sequence,
            origin="websocket",
            message="开始执行",
            steps=total_steps,
        )

    async def _handle_execute_task(
        self,
        websocket: Any,
        data: WebSocketRequest,
    ) -> None:
        """
        加载并执行已保存的任务
        请求: {"action": "execute_task", "name": "xxx.workflow.json"}
        """
        task_name = data.get("name", "")
        if not task_name:
            await websocket.send(
                self._server._json_msg({"event": "error", "message": "name 不能为空"})
            )
            return

        await self._submit_execution(
            websocket,
            (),
            origin="websocket-task",
            message=f"加载任务 '{task_name}'，开始执行",
            steps=0,
            task_name=task_name,
        )

    async def _handle_run_status(self, websocket: Any, data: WebSocketRequest) -> None:
        await self._saved_run_request(websocket, data["run_id"], "status")

    async def _saved_run_request(self, websocket: Any, run_id: str, operation: str) -> None:
        context = CURRENT_WEBSOCKET_REQUEST.get()
        principal = (
            context.correlation.principal or context.correlation.client_id
            if context is not None else "local-websocket"
        )
        tasks = self._server._services.saved_tasks
        try:
            if operation == "status":
                result = await asyncio.to_thread(tasks.get_run, run_id, principal)
                event = "run_status"
            else:
                result = await asyncio.to_thread(tasks.control_run, run_id, principal, operation)
                event = {"cancel": "stopped", "pause": "paused", "resume": "resumed"}[operation]
        except TaskServiceError as exc:
            await websocket.send(self._server._json_msg(
                {"event": "error", "code": exc.code, "message": str(exc)},
            ))
            return
        await websocket.send(self._server._json_msg({"event": event, **result}))

    async def _handle_stop(self, websocket: Any, data: WebSocketRequest) -> None:
        """请求协作式停止任务；该接口不会触发设备硬件急停。"""
        if "run_id" in data:
            await self._saved_run_request(websocket, data["run_id"], "cancel")
            return
        if self._server._services.execution.snapshot().active:
            if self._server._ai_execution_pending:
                self._server._execution_had_failure = True  # 人工停止视为未成功完成
            try:
                self._server._services.execution.cancel_one()
            except ExecutionStateError as exc:
                await self._send_control_error(websocket, exc)
                return
            await websocket.send(
                self._server._json_msg(
                    {
                        "event": "stopped",
                        "message": "已发送任务停止请求（非硬件急停）",
                    }
                )
            )
        else:
            await websocket.send(
                self._server._json_msg(
                    {"event": "error", "message": "当前没有正在执行的序列"}
                )
            )

    async def _handle_quick_stop(
        self,
        websocket: Any,
        data: WebSocketRequest,
    ) -> None:
        del data
        await self._handle_safety_stop(websocket, StopMode.QUICK)

    async def _handle_emergency_stop(
        self,
        websocket: Any,
        data: WebSocketRequest,
    ) -> None:
        del data
        await self._handle_safety_stop(websocket, StopMode.EMERGENCY)

    async def _handle_safety_stop(
        self,
        websocket: Any,
        mode: StopMode,
    ) -> None:
        report = await asyncio.to_thread(self._server._services.safety.stop, mode)
        if report.execution_before.active and self._server._ai_execution_pending:
            self._server._execution_had_failure = True
        await websocket.send(
            self._server._json_msg(
                {
                    "event": "safety_stop_completed",
                    "report": report.to_dict(),
                }
            )
        )

    async def _send_control_error(self, websocket: Any, error: ExecutionStateError) -> None:
        await websocket.send(self._server._json_msg(
            {"event": "error", "code": "invalid_execution_state", "message": str(error)},
        ))

    async def _handle_pause(self, websocket: Any, data: WebSocketRequest) -> None:
        await self._pause_or_resume(websocket, data, pause=True)

    async def _handle_resume(self, websocket: Any, data: WebSocketRequest) -> None:
        await self._pause_or_resume(websocket, data, pause=False)

    async def _pause_or_resume(
        self, websocket: Any, data: WebSocketRequest, *, pause: bool,
    ) -> None:
        if "run_id" in data:
            await self._saved_run_request(websocket, data["run_id"], "pause" if pause else "resume")
            return
        execution = self._server._services.execution
        snapshot = execution.snapshot()
        if len(snapshot.active_run_ids) > 1:
            await self._send_control_error(websocket, ExecutionStateError("多个任务正在执行，请指定 run_id"))
            return
        expected = ExecutionState.RUNNING if pause else ExecutionState.PAUSED
        if snapshot.state is not expected:
            message = "无法暂停：未在执行或已暂停" if pause else "无法恢复：未处于暂停状态"
            await websocket.send(self._server._json_msg({"event": "error", "message": message}))
            return
        try:
            run_id = execution.pause() if pause else execution.resume()
        except ExecutionStateError as exc:
            await self._send_control_error(websocket, exc)
            return
        await websocket.send(self._server._json_msg(
            {
                "event": "paused" if pause else "resumed",
                "message": "已发送暂停请求" if pause else "已发送恢复请求",
                "run_id": run_id,
            },
        ))

    async def _submit_execution(
        self,
        websocket: Any,
        sequence: Sequence[SequenceEntry],
        *,
        origin: str,
        message: str,
        steps: int,
        task_name: str | None = None,
    ) -> bool:
        gate_lock = threading.Lock()
        pending_events: list[ExecutionEvent] = []
        events_released = False

        def listener(event: ExecutionEvent) -> None:
            nonlocal events_released
            with gate_lock:
                if not events_released:
                    pending_events.append(event)
                    return
            self._on_execution_event(event)

        request_context = CURRENT_WEBSOCKET_REQUEST.get()
        try:
            if task_name is not None:
                correlation = request_context.correlation if request_context is not None else None
                result = await asyncio.to_thread(
                    self._server._services.saved_tasks.run_task,
                    task_name,
                    TaskRequestContext(
                        (correlation.principal or correlation.client_id) if correlation else "local-websocket",
                        correlation.request_id if correlation else uuid4().hex,
                        origin,
                    ),
                    listener=listener,
                )
                run_id = result["run_id"]
                steps = result.get("steps", 0)
                if result["duplicate"]:
                    await websocket.send(self._server._json_msg({"event": "accepted", **result}))
                    return True
            else:
                handle = self._server._services.execution.start_entries(
                    sequence, origin=origin, listener=listener,
                )
                run_id = handle.run_id
        except Exception as exc:
            await websocket.send(
                self._server._json_msg(
                    {
                        "event": "error",
                        "message": f"提交执行失败: {exc}",
                        "code": getattr(exc, "code", "request_failed"),
                    }
                )
            )
            return False
        if request_context is not None:
            request_context.run_id = run_id
            with self._server._execution_requests_lock:
                self._server._execution_requests[run_id] = (
                    request_context.execution_correlation()
                )
            correlation = request_context.correlation
            self._server._audit(
                client_id=correlation.client_id,
                principal=correlation.principal,
                action=correlation.action,
                request_id=correlation.request_id,
                outcome="accepted",
                run_id=run_id,
            )
            request_context.initial_audit_recorded = True
        await self._server._broadcast(
            {
                "event": "accepted",
                "run_id": run_id,
                "message": message,
                "steps": steps,
            }
        )
        with gate_lock:
            for event in pending_events:
                self._on_execution_event(event)
            pending_events.clear()
            events_released = True
        return True

    def _parse_sequence(self, raw: list[dict[str, Any]]) -> list[SequenceEntry]:
        """
        将前端传来的 JSON 数组转换为 SequenceEntry 列表。

        支持三种格式:
        1. 结构节点: kind 为 loop 或 parallel
        2. 完整格式: {"uuid": "...", "definition": {...}, "status": "PENDING"}
        3. 简化格式: {"name": "...", "type": "MOVE_TO_POINT", "parameters": {...}}
        """
        sequence: list[SequenceEntry] = []
        for item_data in raw:
            if item_data.get("kind") in {"loop", "parallel"}:
                entry = sequence_entry_from_dict(item_data)
                _reset_entry(entry)
                sequence.append(entry)
            elif "definition" in item_data:
                seq_item = SequenceItem.from_dict(item_data)
                seq_item.status = SequenceItemStatus.PENDING
                sequence.append(seq_item)
            else:
                action_def = ActionDefinition.from_dict(
                    {
                        "id": item_data.get("id", ""),
                        "name": item_data.get("name", "未命名动作"),
                        "type": item_data.get("type", ""),
                        "parameters": item_data.get("parameters", {}),
                    }
                )
                seq_item = SequenceItem.from_definition(action_def)
                seq_item.status = SequenceItemStatus.PENDING
                sequence.append(seq_item)

        return sequence

    def _on_execution_event(self, event: ExecutionEvent) -> None:
        """Translate execution-domain events to the WebSocket protocol."""
        event_type = event.event_type
        metadata = self._execution_metadata(event)
        if event_type is ExecutionEventType.STEP_STARTED:
            self._on_step_started(
                event.index or 0,
                event.item,
                event.data,
                metadata,
            )
        elif event_type is ExecutionEventType.STEP_COMPLETED:
            self._on_step_completed(
                event.index or 0,
                event.item,
                metadata,
            )
        elif event_type is ExecutionEventType.STEP_FAILED:
            self._on_step_failed(
                event.index or 0,
                event.item,
                event.message,
                event.data,
                metadata,
            )
        elif event_type is ExecutionEventType.LOOP_PROGRESS:
            self._on_loop_progress(
                str(event.data["loop_uuid"]),
                int(event.data["current_iteration"]),
                int(event.data["total_iterations"]),
                metadata,
            )
        elif event_type is ExecutionEventType.LOG:
            self._on_log(event.message, event.level, metadata)
        elif event_type is ExecutionEventType.FAILED:
            self._server._execution_had_failure = True
            if event.message:
                self._on_log(event.message, "error", metadata)
            self._on_finished(event, metadata)
        elif event_type is ExecutionEventType.CANCELLED:
            self._server._execution_had_failure = True
            self._on_finished(event, metadata)
        elif event_type is ExecutionEventType.SUCCEEDED:
            self._on_finished(event, metadata)

    def _execution_metadata(
        self,
        event: ExecutionEvent,
    ) -> dict[str, Any]:
        with self._server._execution_requests_lock:
            correlation = self._server._execution_requests.get(event.run_id)
        metadata: dict[str, Any] = {
            "run_id": event.run_id,
            "origin": event.origin,
        }
        if correlation is not None:
            metadata.update(
                {
                    "request_id": correlation.request_id,
                    "action": correlation.action,
                }
            )
        return metadata

    def _on_step_started(
        self,
        index: int,
        item: SequenceItem,
        control_policy: dict[str, Any],
        metadata: dict[str, Any],
    ) -> None:
        self._server._broadcast_threadsafe(
            {
                "event": "step_started",
                "index": index,
                "name": item.definition.name,
                "status": item.status.value,
                "control_policy": control_policy,
                **metadata,
            }
        )

    def _on_step_completed(
        self,
        index: int,
        item: SequenceItem,
        metadata: dict[str, Any],
    ) -> None:
        self._server._broadcast_threadsafe(
            {
                "event": "step_completed",
                "index": index,
                "name": item.definition.name,
                **metadata,
            }
        )

    def _on_step_failed(
        self,
        index: int,
        item: SequenceItem,
        error: str,
        failure: dict[str, Any],
        metadata: dict[str, Any],
    ) -> None:
        self._server._execution_had_failure = True
        self._server._broadcast_threadsafe(
            {
                "event": "step_failed",
                "index": index,
                "name": item.definition.name,
                "error": error,
                "failure": failure,
                **metadata,
            }
        )

    def _on_loop_progress(
        self,
        loop_uuid: str,
        current_iteration: int,
        total_iterations: int,
        metadata: dict[str, Any],
    ) -> None:
        self._server._broadcast_threadsafe(
            {
                "event": "loop_progress",
                "loop_uuid": loop_uuid,
                "current_iteration": current_iteration,
                "total_iterations": total_iterations,
                **metadata,
            }
        )

    def _on_log(
        self,
        message: str,
        level: str = "info",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        log_fn = {"warn": logger.warning, "error": logger.error}.get(level, logger.info)
        log_fn(message)
        self._server._broadcast_threadsafe(
            {
                "event": "log",
                "level": level,
                "message": message,
                **(metadata or {}),
            }
        )

    def _on_finished(
        self,
        event: ExecutionEvent,
        metadata: dict[str, Any],
    ) -> None:
        succeeded = event.event_type is ExecutionEventType.SUCCEEDED
        if self._server._ai_execution_pending:
            self._server._ai_execution_pending = False
            success = not self._server._execution_had_failure
            self._server._broadcast_threadsafe(
                {
                    "event": "ai_execution_finished",
                    "success": success,
                    "message": "AI 序列执行完成" if success else "AI 序列执行失败",
                    **metadata,
                }
            )
        self._server._broadcast_threadsafe(
            {
                "event": "execution_finished",
                "state": event.event_type.value,
                "success": succeeded,
                "error": event.message or None,
                "outputs": event.data.get("outputs", {}),
                "outputs_complete": event.data.get("outputs_complete", False),
                "failure": {
                    "code": event.data.get("code") or None,
                    "operation": event.data.get("operation") or None,
                    "device_id": event.data.get("device_id") or None,
                },
                **metadata,
            }
        )
        with self._server._execution_requests_lock:
            correlation = self._server._execution_requests.pop(
                event.run_id,
                None,
            )
        if correlation is not None:
            self._server._audit(
                client_id=correlation.client_id,
                principal=correlation.principal,
                action=correlation.action,
                request_id=correlation.request_id,
                run_id=event.run_id,
                outcome=event.event_type.value,
                code=event.data.get("code") or None,
            )


def _reset_entry(entry: SequenceEntry) -> None:
    if isinstance(entry, SequenceItem):
        entry.status = SequenceItemStatus.PENDING
        return
    if isinstance(entry, LoopBlock):
        entry.current_iteration = 0
        for child in entry.items:
            _reset_entry(child)
        return
    if isinstance(entry, SubworkflowBlock):
        for child in entry.items:
            _reset_entry(child)
        return
    for branch in entry.branches:
        for child in branch.items:
            _reset_entry(child)


def _expanded_step_count(entry: SequenceEntry) -> int:
    if isinstance(entry, SequenceItem):
        return 1
    if isinstance(entry, LoopBlock):
        return entry.repeat_count * sum(
            _expanded_step_count(child) for child in entry.items
        )
    if isinstance(entry, ParallelBlock):
        return sum(
            _expanded_step_count(child)
            for branch in entry.branches
            for child in branch.items
        )
    raise TypeError(f"unsupported sequence entry: {type(entry).__name__}")
