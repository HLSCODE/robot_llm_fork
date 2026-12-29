from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from copy import deepcopy
import logging
from threading import Event, RLock, Thread
import time
from typing import Any, Protocol
from uuid import uuid4

from ..devices import ResourceArbiter, ResourceLease
from ..domain.execution_plan import ExecutionPlan, ExecutionStepIdentity
from ..observability.logging_config import log_context
from .action_control import ActionControlPolicy
from .handler_api import (
    ActionHandlerResult,
    ActionResultCode,
)
from .control import ExecutionControl
from .models import (
    EngineResult,
    ExecutionAlreadyRunningError,
    ExecutionEvent,
    ExecutionEventType,
    ExecutionSnapshot,
    ExecutionState,
    ExecutionStateError,
)


logger = logging.getLogger(__name__)
ExecutionListener = Callable[[ExecutionEvent], None]
_EVENT_STATES = {
    ExecutionEventType.STARTED: ExecutionState.RUNNING,
    ExecutionEventType.PAUSED: ExecutionState.PAUSED,
    ExecutionEventType.RESUMED: ExecutionState.RUNNING,
    ExecutionEventType.CANCELLING: ExecutionState.CANCELLING,
    ExecutionEventType.SUCCEEDED: ExecutionState.SUCCEEDED,
    ExecutionEventType.FAILED: ExecutionState.FAILED,
    ExecutionEventType.CANCELLED: ExecutionState.CANCELLED,
}


@dataclass(frozen=True, slots=True)
class EngineCallbacks:
    on_step_started: Callable[
        [ExecutionStepIdentity, Any, ActionControlPolicy],
        None,
    ]
    on_step_completed: Callable[[ExecutionStepIdentity, Any], None]
    on_step_failed: Callable[
        [ExecutionStepIdentity, Any, ActionHandlerResult],
        None,
    ]
    on_loop_progress: Callable[[str, int, int], None]
    on_parallel_branch: Callable[[str, str, str, str], None]
    on_log: Callable[[str, str], None]


class ExecutionEngine(Protocol):
    def run(
        self,
        plan: ExecutionPlan,
        control: ExecutionControl,
        callbacks: EngineCallbacks,
    ) -> EngineResult: ...


class ExecutionWorker(Protocol):
    def start(self) -> None: ...
    def is_alive(self) -> bool: ...
    def join(self, timeout: float | None = None) -> None: ...


ExecutionWorkerFactory = Callable[[Callable[[], None], str], ExecutionWorker]


def _create_execution_worker(
    target: Callable[[], None],
    name: str,
) -> ExecutionWorker:
    return Thread(target=target, daemon=True, name=name)


EngineRun = Callable[[ExecutionPlan, ExecutionControl, EngineCallbacks], EngineResult]


@dataclass(frozen=True, slots=True)
class PreparedTask:
    """A validated plan, resource claims and its run-local execution bindings."""

    devices: tuple[str, ...]
    claims: frozenset[str]
    shared_devices: frozenset[str]
    execute: EngineRun


class ExecutionHandle:
    """One worker's state and control. Handles never redirect to a newer run."""

    def __init__(
        self,
        run_id: str,
        origin: str,
        plan: ExecutionPlan,
        task: PreparedTask,
        lease: ResourceLease | None,
        listener: ExecutionListener | None,
        worker_factory: ExecutionWorkerFactory,
        state_changed: Callable[[], None] | None = None,
    ) -> None:
        self.run_id = run_id
        self._origin = origin
        self._lock = RLock()
        self._control = ExecutionControl()
        self._listener = listener
        self._state_changed = state_changed
        self._lease = lease
        self._launched = Event()
        self._state = ExecutionState.STARTING
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._result = EngineResult(success=False, outputs_complete=False)
        self._thread = worker_factory(
            lambda: self._run(plan, task.execute),
            f"ExecutionManager-{run_id[:8]}",
        )

    @property
    def occupied(self) -> bool:
        """Also exclude new submissions while terminal callbacks are draining."""
        with self._lock:
            return not self._state.terminal or self._thread.is_alive()

    def _start(self) -> None:
        self._emit(ExecutionEventType.ACCEPTED)
        try:
            self._thread.start()
        except Exception:
            self._finish(
                EngineResult(
                    success=False,
                    error="failed to start execution worker",
                    error_code=ActionResultCode.INTERNAL_ERROR.value,
                    error_operation="execution.worker.start",
                    outputs_complete=False,
                )
            )
            raise
        finally:
            self._launched.set()

    def pause(self) -> None:
        with self._lock:
            if self._state is not ExecutionState.RUNNING:
                raise ExecutionStateError(f"cannot pause execution in state {self._state.value}")
            self._control.pause()
            self._state = ExecutionState.PAUSED
        self._emit(ExecutionEventType.PAUSED)

    def resume(self) -> None:
        with self._lock:
            if self._state is not ExecutionState.PAUSED:
                raise ExecutionStateError(f"cannot resume execution in state {self._state.value}")
            self._control.resume()
            self._state = ExecutionState.RUNNING
        self._emit(ExecutionEventType.RESUMED)

    def cancel(self) -> None:
        if self._request_cancel():
            self._emit(ExecutionEventType.CANCELLING)

    def _request_cancel(self) -> bool:
        with self._lock:
            if self._state is ExecutionState.CANCELLING:
                return False
            if self._state.terminal:
                raise ExecutionStateError("there is no active execution")
            self._control.cancel()
            self._state = ExecutionState.CANCELLING
            return True

    def snapshot(self) -> ExecutionSnapshot:
        with self._lock:
            result = self._result
            return ExecutionSnapshot(
                run_id=self.run_id,
                state=self._state,
                origin=self._origin,
                error=result.error,
                error_code=result.error_code,
                error_operation=result.error_operation,
                error_device_id=result.error_device_id,
                error_category=result.error_category,
                raw_error_code=result.raw_error_code,
                started_at=self._started_at,
                finished_at=self._finished_at,
                outputs=deepcopy(result.outputs),
                outputs_complete=result.outputs_complete
                and self._state is ExecutionState.SUCCEEDED,
                active_run_ids=() if self._state.terminal else (self.run_id,),
            )

    def wait(self, timeout: float | None = None) -> ExecutionSnapshot:
        deadline = None if timeout is None else time.monotonic() + timeout
        if self._launched.wait(timeout) and self._thread.is_alive():
            self._thread.join(timeout=_remaining(deadline))
        return self.snapshot()

    def _run(self, plan: ExecutionPlan, execute: EngineRun) -> None:
        with log_context(run_id=self.run_id, operation="execution.run"):
            with self._lock:
                cancelled = self._control.cancel_requested
                if not cancelled:
                    self._state = ExecutionState.RUNNING
                self._started_at = time.time()
            if cancelled:
                result = EngineResult(success=False, cancelled=True)
            else:
                logger.info("Execution started: origin=%s", self._origin)
                self._emit(ExecutionEventType.STARTED)
                try:
                    result = execute(plan, self._control, self._callbacks())
                except Exception as exc:
                    logger.exception("Unhandled execution engine error: run_id=%s", self.run_id)
                    result = EngineResult(
                        success=False,
                        error=str(exc),
                        error_code=ActionResultCode.INTERNAL_ERROR.value,
                        error_operation="execution.engine.run",
                    )
            self._finish(result)
            logger.info("Execution finished: state=%s", self._state.value)

    def _finish(self, result: EngineResult) -> None:
        if self._lease is not None:
            self._lease.release()
        with self._lock:
            if result.cancelled or self._control.cancel_requested:
                event = ExecutionEventType.CANCELLED
            elif result.success:
                event = ExecutionEventType.SUCCEEDED
            else:
                event = ExecutionEventType.FAILED
            self._state = _EVENT_STATES[event]
            self._finished_at = time.time()
            self._result = replace(result, outputs=deepcopy(result.outputs))
        self._emit(
            event,
            message=result.error,
            level="error" if event is ExecutionEventType.FAILED else "info",
            data={
                "code": result.error_code,
                "operation": result.error_operation,
                "device_id": result.error_device_id,
                "error_category": result.error_category,
                "raw_error_code": result.raw_error_code,
                "outputs": deepcopy(result.outputs),
                "outputs_complete": result.outputs_complete
                and event is ExecutionEventType.SUCCEEDED,
            },
        )

    def _callbacks(self) -> EngineCallbacks:
        return EngineCallbacks(
            on_step_started=lambda identity, item, policy: self._emit(
                ExecutionEventType.STEP_STARTED,
                index=identity.runtime_index,
                item=item,
                data={**policy.to_event_data(), **identity.to_event_data()},
            ),
            on_step_completed=lambda identity, item: self._emit(
                ExecutionEventType.STEP_COMPLETED,
                index=identity.runtime_index,
                item=item,
                data=identity.to_event_data(),
            ),
            on_step_failed=lambda identity, item, failure: self._emit(
                ExecutionEventType.STEP_FAILED,
                index=identity.runtime_index,
                item=item,
                message=failure.message,
                level="error",
                data={**failure.to_event_data(), **identity.to_event_data()},
            ),
            on_loop_progress=lambda loop_uuid, current, total: self._emit(
                ExecutionEventType.LOOP_PROGRESS,
                data={
                    "loop_uuid": loop_uuid,
                    "current_iteration": current,
                    "total_iterations": total,
                },
            ),
            on_parallel_branch=lambda parallel_id, branch_id, state, error: (
                self._emit_parallel_branch(
                    parallel_id,
                    branch_id,
                    state,
                    error,
                )
            ),
            on_log=self._on_log,
        )

    def _on_log(self, message: str, level: str = "info") -> None:
        self._emit(ExecutionEventType.LOG, message=message, level=level)

    def _emit_parallel_branch(
        self,
        parallel_id: str,
        branch_id: str,
        state: str,
        error: str,
    ) -> None:
        event_type = {
            "started": ExecutionEventType.PARALLEL_BRANCH_STARTED,
            "completed": ExecutionEventType.PARALLEL_BRANCH_COMPLETED,
            "failed": ExecutionEventType.PARALLEL_BRANCH_FAILED,
            "cancelled": ExecutionEventType.PARALLEL_BRANCH_CANCELLED,
        }.get(state)
        if event_type is None:
            raise ValueError(f"unknown parallel branch state: {state}")
        self._emit(
            event_type,
            message=error,
            level="error" if state == "failed" else "info",
            data={
                "parallel_id": parallel_id,
                "branch_id": branch_id,
                "branch_state": state,
            },
        )

    def _emit(
        self,
        event_type: ExecutionEventType,
        *,
        index: int | None = None,
        item: Any = None,
        message: str = "",
        level: str = "info",
        data: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            expected_state = _EVENT_STATES.get(event_type)
            if expected_state is not None and self._state is not expected_state:
                return
            listener = self._listener
            origin = self._origin
        if self._state_changed is not None and (
            expected_state is not None or event_type is ExecutionEventType.ACCEPTED
        ):
            self._state_changed()
        if listener is None:
            return

        event = ExecutionEvent(
            run_id=self.run_id,
            event_type=event_type,
            origin=origin,
            index=index,
            item=item,
            message=message,
            level=level,
            data=data or {},
        )
        try:
            listener(event)
        except Exception:
            logger.exception(
                "Execution event listener failed: run_id=%s event=%s",
                self.run_id,
                event_type.value,
            )


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


@dataclass(frozen=True, slots=True)
class _Slot:
    handle: ExecutionHandle
    # None is an exclusive submission (GUI, AI, ad hoc or serial mode).
    claims: frozenset[str] | None


class ExecutionManager:
    """One process-wide admission gate, with one isolated worker per accepted run."""

    def __init__(
        self,
        engine: ExecutionEngine,
        resource_arbiter: ResourceArbiter,
        execution_resources: Callable[[ExecutionPlan], tuple[str, ...]],
        *,
        worker_factory: ExecutionWorkerFactory = _create_execution_worker,
        max_concurrent_tasks: int = 1,
        prepare_task: Callable[[ExecutionPlan], PreparedTask] | None = None,
    ) -> None:
        if type(max_concurrent_tasks) is not int or max_concurrent_tasks < 1:
            raise ValueError("max_concurrent_tasks must be a positive integer")
        if max_concurrent_tasks > 1 and prepare_task is None:
            raise ValueError("concurrent tasks require a resource-aware task preparer")
        self._engine = engine
        self._resource_arbiter = resource_arbiter
        self._execution_resources = execution_resources
        self._worker_factory = worker_factory
        self._prepare_task = prepare_task if max_concurrent_tasks > 1 else None
        self._limit = max_concurrent_tasks
        self._lock = RLock()
        self._runs: dict[str, _Slot] = {}
        self._state_listeners: dict[str, Callable[[], None]] = {}
        self._stopping = 0

    def subscribe_state_changes(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Signal snapshot invalidation for all origins, without forwarding run-local events."""
        token = uuid4().hex
        with self._lock:
            self._state_listeners[token] = listener

        def unsubscribe() -> None:
            with self._lock:
                self._state_listeners.pop(token, None)

        return unsubscribe

    def _notify_state_changed(self) -> None:
        with self._lock:
            listeners = tuple(self._state_listeners.values())
        for listener in listeners:
            try:
                listener()
            except Exception:
                logger.exception("Execution state listener failed")

    @contextmanager
    def block_submissions(self) -> Iterator[None]:
        """Keep admission closed during cleanup and until stopped workers really exit."""
        with self._lock:
            self._stopping += 1
            # A timed-out SDK call can outlive the stop report. Such workers
            # remain exclusive, including against tasks targeting the other arm.
            self._runs = {key: _Slot(slot.handle, None) for key, slot in self._runs.items()}
        try:
            yield
        finally:
            with self._lock:
                self._stopping -= 1

    def required_resources(self, plan: ExecutionPlan) -> tuple[str, ...]:
        if not plan.root.children:
            raise ValueError("execution plan must not be empty")
        return tuple(self._execution_resources(plan))

    def check_saved_task(self, plan: ExecutionPlan) -> tuple[str, ...]:
        """Non-reserving preflight. Admission is repeated atomically on submit."""
        task = self._prepare_task(plan) if self._prepare_task is not None else None
        with self._lock:
            self._check_admission(task.claims if task is not None else None)
        return task.devices if task is not None else self.required_resources(plan)

    def _check_admission(self, claims: frozenset[str] | None) -> None:
        if self._stopping:
            raise ExecutionAlreadyRunningError("正在执行安全停止")
        occupied = [slot for slot in self._runs.values() if slot.handle.occupied]
        if not occupied:
            return
        if claims is None or any(slot.claims is None for slot in occupied):
            raise ExecutionAlreadyRunningError("已有任务正在执行，不能同时启动独占任务")
        if len(occupied) >= self._limit:
            raise ExecutionAlreadyRunningError(f"并发任务数已达到上限 {self._limit}")
        for slot in occupied:
            if slot.claims and (conflict := claims & slot.claims):
                raise ExecutionAlreadyRunningError(f"任务资源冲突：{', '.join(sorted(conflict))}")

    def submit(
        self,
        plan: ExecutionPlan,
        *,
        origin: str,
        listener: ExecutionListener | None = None,
        saved_task: bool = False,
    ) -> ExecutionHandle:
        if not plan.root.children:
            raise ValueError("execution plan must not be empty")
        if saved_task and self._prepare_task is not None:
            task = self._prepare_task(plan)
            claims: frozenset[str] | None = task.claims
        else:
            task = PreparedTask(
                self.required_resources(plan), frozenset(), frozenset(), self._engine.run
            )
            claims = None
        with self._lock:
            self._check_admission(claims)
            run_id = uuid4().hex
            lease = None
            if task.devices:
                lease = self._resource_arbiter.acquire(
                    owner_id=f"execution:{run_id}",
                    resources=task.devices,
                    shared=task.shared_devices,
                )
            try:
                handle = ExecutionHandle(
                    run_id,
                    origin,
                    plan,
                    task,
                    lease,
                    listener,
                    self._worker_factory,
                    state_changed=self._notify_state_changed,
                )
            except Exception:
                if lease is not None:
                    lease.release()
                raise
            self._runs = {key: slot for key, slot in self._runs.items() if slot.handle.occupied}
            self._runs[run_id] = _Slot(handle, claims)
        handle._start()
        return handle

    def _handles(self, run_id: str | None) -> tuple[ExecutionHandle, ...]:
        with self._lock:
            if run_id is not None:
                if run_id not in self._runs:
                    raise ExecutionStateError(f"unknown run '{run_id}'")
                return (self._runs[run_id].handle,)
            return tuple(slot.handle for slot in self._runs.values())

    def _one(self, run_id: str | None) -> ExecutionHandle:
        handles = self._handles(run_id)
        if run_id is None:
            handles = tuple(handle for handle in handles if handle.snapshot().active)
        if not handles:
            raise ExecutionStateError("there is no active execution")
        if len(handles) != 1:
            raise ExecutionStateError("多个任务正在执行，请指定 run_id")
        return handles[0]

    def pause(self, run_id: str | None = None) -> str:
        handle = self._one(run_id)
        handle.pause()
        return handle.run_id

    def resume(self, run_id: str | None = None) -> str:
        handle = self._one(run_id)
        handle.resume()
        return handle.run_id

    def cancel_one(self) -> None:
        self._one(None).cancel()

    def cancel(self, run_id: str | None = None) -> None:
        if run_id is not None:
            self._one(run_id).cancel()
            return
        # Signal every worker before any journal or subscriber can block us.
        cancelled = False
        notify = []
        for handle in self._handles(None):
            try:
                if handle._request_cancel():
                    notify.append(handle)
                cancelled = True
            except ExecutionStateError:
                # This worker reached a terminal state while cancellation was requested.
                continue
        if not cancelled:
            raise ExecutionStateError("there is no active execution")
        for handle in notify:
            handle._emit(ExecutionEventType.CANCELLING)

    def snapshot(self, run_id: str | None = None) -> ExecutionSnapshot:
        with self._lock:
            return _summary(tuple(handle.snapshot() for handle in self._handles(run_id)))

    def wait(
        self,
        run_id: str | None = None,
        timeout: float | None = None,
    ) -> ExecutionSnapshot:
        handles = self._handles(run_id)
        if not handles:
            raise ExecutionStateError("there is no execution")
        deadline = None if timeout is None else time.monotonic() + timeout
        for handle in handles:
            handle.wait(_remaining(deadline))
        return _summary(tuple(handle.snapshot() for handle in handles))


def _summary(snapshots: tuple[ExecutionSnapshot, ...]) -> ExecutionSnapshot:
    """Never label the process idle or report one run's outputs for another."""
    if not snapshots:
        return ExecutionSnapshot(None, ExecutionState.IDLE)
    active = [s for s in snapshots if s.active]
    if not active:
        return max(snapshots, key=lambda s: s.finished_at or 0.0)
    if len(active) == 1:
        return active[0]
    states = {s.state for s in active}
    state = next(
        s
        for s in (
            ExecutionState.RUNNING,
            ExecutionState.STARTING,
            ExecutionState.PAUSED,
            ExecutionState.CANCELLING,
        )
        if s in states
    )
    return ExecutionSnapshot(
        None,
        state,
        origin="multiple",
        active_run_ids=tuple(s.run_id for s in active if s.run_id is not None),
    )
