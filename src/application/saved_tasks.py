"""Transport-independent saved-workflow execution and durable request receipts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import re
import sqlite3
from threading import RLock
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from ..execution import ExecutionEvent, ExecutionEventType
from ..execution.models import ExecutionAlreadyRunningError, ExecutionStateError
from ..devices import ResourceBusyError
from ..domain.hole_inventory import InventoryLayout
from ..persistence.hole_inventory import InventoryRequestError, ShakerInventory, StationInventory
from ..persistence.tube_racks import TubeRacks
from .station_inventory import describe_stations, inventory_parameters, stock_status
from .task_inputs import bind_task_arguments, normalize_arguments

if TYPE_CHECKING:
    from .composition import CompositionService
    from .services import ExecutionService
    from .workflow_compiler import WorkflowCompiler
    from .workflow_preflight import WorkflowPreflightService
    from ..execution.manager import ExecutionHandle, ExecutionListener
    from ..execution.handlers.shaker import ShakerStation

logger = logging.getLogger(__name__)
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_ACTIVE = {"accepted", "running", "paused", "cancelling"}
_RUN_STATES = {
    ExecutionEventType.ACCEPTED: "accepted",
    ExecutionEventType.STARTED: "running",
    ExecutionEventType.PAUSED: "paused",
    ExecutionEventType.RESUMED: "running",
    ExecutionEventType.CANCELLING: "cancelling",
    ExecutionEventType.SUCCEEDED: "succeeded",
    ExecutionEventType.FAILED: "failed",
    ExecutionEventType.CANCELLED: "cancelled",
}
_PROGRESS_EVENTS = {ExecutionEventType.STEP_STARTED, ExecutionEventType.STEP_COMPLETED}


class TaskRunJournalPort(Protocol):
    def find_request(self, principal: str, request_id: str) -> dict[str, Any] | None: ...
    def find_run(self, principal: str, run_id: str) -> dict[str, Any] | None: ...
    def discard_unstarted(self, principal: str, request_id: str, provisional: str) -> None: ...
    def reserve(
        self,
        principal: str,
        request_id: str,
        task: str,
        run_id: str,
        *,
        arguments: dict[str, Any] | None = None,
    ) -> None: ...
    def update(
        self,
        principal: str,
        request_id: str,
        status: str,
        result: dict[str, Any],
        *,
        run_id: str | None = None,
    ) -> None: ...


class TaskServiceError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class TaskRequestContext:
    principal: str
    request_id: str
    origin: str


class SavedTaskService:
    """One shared submission gate. Never connects devices or changes the editor.

    Receipts survive restart; nonterminal receipts become unknown, never replayed.
    SQLite connections are short-lived, so application shutdown owns no DB handle.
    """

    def __init__(
        self,
        composition: CompositionService,
        compiler: WorkflowCompiler,
        preflight: WorkflowPreflightService,
        execution: ExecutionService,
        journal: TaskRunJournalPort,
        *,
        allowlist: tuple[str, ...] = (),
        racks: TubeRacks | None = None,
        shakers: Mapping[str, ShakerStation] | None = None,
        shaker_inventory: ShakerInventory | None = None,
        inventory_history_limit: int = 10000,
        inventory_retention_seconds: float = 604800,
    ) -> None:
        self._composition = composition
        self._compiler = compiler
        self._preflight = preflight
        self._execution = execution
        self._journal = journal
        self._lock = RLock()
        self._handles: dict[str, ExecutionHandle] = {}
        self._allowlist = {name.removesuffix(".workflow.json") for name in allowlist}
        self._racks = racks
        self._shakers = shakers or {}
        self._shaker_inventory = shaker_inventory
        self._inventory_history_limit = inventory_history_limit
        self._inventory_retention_seconds = inventory_retention_seconds

    def list_tasks(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in self._composition.list_workflows()
            if not self._allowlist or name.removesuffix(".workflow.json") in self._allowlist
            if self._composition.load_workflow(name).allow_remote
        )

    def list_stations(self) -> list[dict[str, Any]]:
        try:
            return describe_stations(self._racks, self._shakers)
        except (OSError, TypeError, ValueError) as exc:
            raise TaskServiceError("not_ready", "无法读取工位列表，请检查工位配置") from exc

    def rack_inventory(
        self,
        rack: object,
        context: TaskRequestContext,
        *,
        initialize: bool,
        occupied: object = None,
        confirmed: object = False,
    ) -> dict[str, Any]:
        return self._station_inventory(
            self._racks,
            rack,
            context,
            initialize=initialize,
            occupied=occupied,
            confirmed=confirmed,
        )

    def shaker_inventory(
        self,
        shaker: object,
        context: TaskRequestContext,
        *,
        initialize: bool,
        occupied: object = None,
        confirmed: object = False,
    ) -> dict[str, Any]:
        return self._station_inventory(
            self._shaker_inventory,
            shaker,
            context,
            initialize=initialize,
            occupied=occupied,
            confirmed=confirmed,
        )

    def _station_inventory[Layout: InventoryLayout](
        self,
        store: StationInventory[Layout] | None,
        station: object,
        context: TaskRequestContext,
        *,
        initialize: bool,
        occupied: object,
        confirmed: object,
    ) -> dict[str, Any]:
        if store is None:
            raise TaskServiceError("unavailable", "未配置该类型的工位库存服务")
        if not context.principal or not _ID.fullmatch(context.request_id):
            raise TaskServiceError("invalid_request", "需要身份和有效 request_id")
        if not isinstance(station, str) or not station.strip() or not isinstance(confirmed, bool):
            raise TaskServiceError("invalid_request", "需要工位 ID，confirmed 必须为布尔值")
        with self._lock:
            if initialize and self._execution.snapshot().active:
                raise TaskServiceError("busy", "执行期间不能修改工位库存")
            try:
                geometry = store.geometry(station)
                info, indexes = inventory_parameters(
                    station, geometry, initialize=initialize, occupied=occupied
                )
                info["simulation"] = store.simulation
                if indexes is None:
                    snapshot = store.checked_snapshot(station, geometry)
                    return {**info, **stock_status(geometry, snapshot)}
                duplicate = store.initialize_requested(
                    station,
                    geometry,
                    indexes,
                    principal=context.principal,
                    request_id=context.request_id,
                    confirmed=confirmed,
                    retention_seconds=self._inventory_retention_seconds,
                    max_records=self._inventory_history_limit,
                )
                return {
                    **info,
                    "initialized": True,
                    "occupied_count": len(indexes),
                    "duplicate": duplicate,
                }
            except InventoryRequestError as exc:
                raise TaskServiceError(exc.code, str(exc)) from exc
            except (ValueError, TypeError) as exc:
                raise TaskServiceError("invalid_request", str(exc)) from exc
            except (OSError, sqlite3.Error) as exc:
                raise TaskServiceError("not_ready", "无法读取工位配置或处理库存") from exc

    def run_task(
        self,
        task: str,
        context: TaskRequestContext,
        *,
        listener: ExecutionListener | None = None,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not context.principal or not _ID.fullmatch(context.request_id):
            raise TaskServiceError("invalid_request", "需要身份和有效 request_id")
        # Names only: no caller-controlled paths, even within the data directory.
        if (
            not isinstance(task, str)
            or not task.strip()
            or any(c in task for c in ("/", "\\", "\x00"))
        ):
            raise TaskServiceError("invalid_task", "task 必须是已保存任务的名称，不能是路径")
        if self._allowlist and task.removesuffix(".workflow.json") not in self._allowlist:
            raise TaskServiceError("task_forbidden", "该任务不在远程执行白名单中")
        try:
            inputs = normalize_arguments(arguments)
        except ValueError as error:
            raise TaskServiceError("invalid_request", str(error)) from error
        with self._lock:
            previous = self._journal.find_request(context.principal, context.request_id)
            if previous is not None:
                if previous["task"] != task or previous.get("arguments", {}) != inputs:
                    raise TaskServiceError(
                        "request_conflict", "同一 request_id 不能执行不同任务或使用不同参数"
                    )
                return {**previous, "duplicate": True}
            try:
                document = self._composition.load_workflow(task)
            except FileNotFoundError as error:
                raise TaskServiceError("task_not_found", "已保存任务不存在") from error
            except (ValueError, TypeError) as error:
                raise TaskServiceError("invalid_workflow", str(error)) from error
            if not document.allow_remote:
                raise TaskServiceError("task_forbidden", "该任务未允许远程调用")
            try:
                workflow = self._compiler.compile(document)
            except (ValueError, TypeError) as error:
                raise TaskServiceError("invalid_workflow", str(error)) from error
            try:
                bind_task_arguments(
                    workflow.plan, inputs, self._racks, self._shakers, self._shaker_inventory
                )
            except InventoryRequestError as error:
                raise TaskServiceError(error.code, str(error)) from error
            except (ValueError, TypeError) as error:
                raise TaskServiceError("invalid_request", str(error)) from error
            except (OSError, sqlite3.Error) as error:
                raise TaskServiceError("not_ready", "无法读取工位标定或库存") from error
            readiness = self._preflight.check(workflow, saved_task=True)
            if not readiness.ready:
                codes = {issue.code.value for issue in readiness.issues}
                code = "not_ready"
                if "execution_active" in codes:
                    code = "busy"
                elif "inventory_pending" in codes:
                    code = "inventory_pending"
                raise TaskServiceError(code, "; ".join(i.message for i in readiness.issues))
            provisional = uuid4().hex
            try:
                self._journal.reserve(
                    context.principal, context.request_id, task, provisional, arguments=inputs
                )
            except OverflowError as error:
                raise TaskServiceError("history_full", str(error)) from error

            def on_event(event: ExecutionEvent) -> None:
                if event.event_type in _RUN_STATES or event.event_type in _PROGRESS_EVENTS:
                    with self._lock:
                        self._record_event(context, event)
                if listener is not None:
                    listener(event)

            try:
                handle = self._execution.start(
                    workflow.plan, origin=context.origin, listener=on_event, saved_task=True
                )
            except (ExecutionAlreadyRunningError, ResourceBusyError) as error:
                # A controller/manual lease can win between preflight and admission.
                # Never spend a retry key on a task that was not admitted.
                self._journal.discard_unstarted(context.principal, context.request_id, provisional)
                raise TaskServiceError("busy", str(error)) from error
            except Exception as error:
                # Keep the receipt: an ambiguous worker-start failure must not replay.
                self._journal.update(
                    context.principal,
                    context.request_id,
                    "failed",
                    {"code": "submission_failed", "message": str(error)},
                )
                raise
            self._handles[handle.run_id] = handle
            logger.info(
                "Saved task accepted: principal=%s request_id=%s run_id=%s task=%s origin=%s",
                context.principal,
                context.request_id,
                handle.run_id,
                task,
                context.origin,
            )
            return {
                "run_id": handle.run_id,
                "status": "accepted",
                "duplicate": False,
                "steps": len(workflow.steps),
                "arguments": inputs,
            }

    def _record_event(self, context: TaskRequestContext, event: ExecutionEvent) -> None:
        status = _RUN_STATES.get(event.event_type, "running")
        # A step event can be waiting for the journal lock while a control
        # request has already paused/cancelled this run. Never regress its receipt.
        if event.event_type is not ExecutionEventType.ACCEPTED and status in _ACTIVE:
            handle = self._handles.get(event.run_id)
            if handle is None or handle.snapshot().state.value != status:
                return
        if event.event_type in _PROGRESS_EVENTS:
            definition = getattr(event.item, "definition", None)
            result = {
                "progress": {
                    "step_index": event.index,
                    "step_name": getattr(definition, "name", ""),
                    "event": event.event_type.value,
                },
            }
        else:
            result = {**event.data, "message": event.message}
        self._journal.update(
            context.principal, context.request_id, status, result, run_id=event.run_id
        )
        if status not in _ACTIVE:
            self._handles.pop(event.run_id, None)

    def get_run(self, run_id: str, principal: str) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id.strip():
            raise TaskServiceError("invalid_request", "缺少 run_id")
        with self._lock:
            row = self._journal.find_run(principal, run_id)
            if row is None:
                raise TaskServiceError("run_not_found", "运行不存在或不属于当前身份")
            return row

    def cancel_run(self, run_id: str, principal: str) -> dict[str, Any]:
        return self.control_run(run_id, principal, "cancel")

    def control_run(self, run_id: str, principal: str, operation: str) -> dict[str, Any]:
        """Address a single owned run, never fall back to another worker."""
        with self._lock:
            result = self.get_run(run_id, principal)
            if result["status"] not in _ACTIVE:
                if operation == "cancel":
                    return result
                raise TaskServiceError("run_not_active", "该任务已结束")
            handle = self._handles.get(run_id)
            if handle is None:
                raise TaskServiceError("run_unknown", "运行状态未知，不能向其他任务发送控制指令")
            handler = {"pause": handle.pause, "resume": handle.resume, "cancel": handle.cancel}.get(operation)
            if handler is None:
                raise TaskServiceError("invalid_request", "不支持的任务控制指令")
            try:
                handler()
            except ExecutionStateError as error:
                raise TaskServiceError("invalid_execution_state", str(error)) from error
            return {"run_id": run_id, "status": f"{operation}_requested"}
