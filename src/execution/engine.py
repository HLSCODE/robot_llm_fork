"""Synchronous action engine used exclusively by ExecutionManager."""

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar, copy_context
import logging
import sqlite3
from typing import Any
from dataclasses import dataclass, replace
from .outputs import OutputCollector
from ..domain.outputs import OutputDataError

from ..domain.execution_context import ExecutionContext, VisionBranch
from ..domain.parallel_resources import ParallelResourceValidator
from ..domain.robot_profile import normalize_robot_profile_id
from ..domain.models import (
    ActionDefinition,
    ActionType,
    SequenceItem,
    SequenceItemStatus,
)
from ..domain.execution_plan import (
    ExecutionAction,
    ExecutionBranch,
    ExecutionLoop,
    ExecutionNode,
    ExecutionParallel,
    ExecutionPlan,
    ExecutionSequence,
    ExecutionStepIdentity,
    ExecutionSubworkflow,
    iter_execution_steps,
)
from ..devices import DeviceCapability, DeviceNotRegisteredError, DeviceRuntime
from ..devices.runtime.ids import ROBOT_SYSTEM
from ..configuration.settings import (
    CameraRole,
    DeviceSettings,
    ExecutionSettings,
    VisionSettings,
)
from .action_control import (
    BASE_MOVE_CONTROL_POLICIES,
    MANIPULATE_CONTROL_POLICIES,
    MOVE_CONTROL_POLICIES,
    ActionControlPolicy,
    resolve_base_move_control_policy,
    resolve_change_tool_control_policy,
    resolve_inspect_control_policy,
    resolve_manipulate_control_policy,
    resolve_move_control_policy,
    resolve_trajectory_control_policy,
    resolve_centrifuge_control_policy,
    resolve_shaker_control_policy,
    resolve_vision_capture_control_policy,
    resolve_meniscus_control_policy,
    resolve_vision_relocalization_control_policy,
    resolve_wait_control_policy,
    validate_control_policy_routes,
)
from .handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionResultCode,
    ActionTimeoutError,
)
from .handler_registry import ActionHandlerRegistry
from .control import ExecutionControl
from .handlers import (
    BaseMoveActionHandler,
    BodyMoveActionHandler,
    ChangeToolActionHandler,
    InspectActionHandler,
    MotionHandlerOptions,
    MoveActionHandler,
    RobotMoveActionHandler,
    TrajectoryActionHandler,
    TrajectoryHandlerOptions,
    VisionCaptureActionHandler,
    VisionRelocalizationActionHandler,
    WaitActionHandler,
    CentrifugeHandler,
    CentrifugePoints,
    CentrifugePointSource,
    ShakerHandler,
    ShakerStation,
    create_manipulation_handler,
)
from .handlers.vision import CameraRuntimeControl, MeniscusActionHandler
from .handlers.rack import RackHandler
from .parallel_transfers import check_parallel_transfers
from ..persistence.hole_inventory import ShakerInventory
from ..persistence.tube_racks import TubeRacks
from ..persistence.user_frames import UserFrames
from .manager import EngineCallbacks, PreparedTask
from .models import EngineResult, ParallelResourceConflictError
from ..vision.service import VisionService

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Transfers:
    rack: RackHandler
    centrifuge: CentrifugeHandler
    shaker: ShakerHandler

    def branch(self) -> "_Transfers":
        return _Transfers(self.rack.branch(), self.centrifuge.branch(), self.shaker.branch())

    def close(self) -> None:
        self.rack.end_run()
        self.centrifuge.end_run()
        self.shaker.end_run()

    def unfinished(self) -> str:
        if self.rack.current is not None:
            return "试管架"
        if self.centrifuge.current is not None:
            return "离心机"
        if self.shaker.current is not None:
            return "振荡仪"
        return ""


@dataclass(frozen=True, slots=True)
class _RunContext:
    callbacks: EngineCallbacks
    outputs: OutputCollector


class ActionEngine:
    """Execute one action sequence synchronously against DeviceRuntime."""

    _ACTION_OPERATION = "action.execute"
    _RUN_STEP_OPERATION = "action_engine.run_step"
    _TIMEOUT_CONFIGURATION_OPERATION = "action.configure_timeout"
    _CONTROL_POLICY_OPERATION = "action.control_policy.validate"

    def __init__(
        self,
        device_runtime: DeviceRuntime,
        execution_settings: ExecutionSettings,
        device_settings: DeviceSettings,
        vision_settings: VisionSettings,
        external_localization_reader: Callable[..., dict[str, Any] | None],
        execution_context: ExecutionContext,
        vision_service: VisionService,
        *,
        camera_runtime: CameraRuntimeControl | None = None,
        robot_profile_id: str = "unscoped",
        tube_racks: TubeRacks | None = None,
        user_frames: UserFrames | None = None,
        rack_velocity: int = 10,
        centrifuge_points: CentrifugePointSource | None = None,
        shaker_stations: Mapping[str, ShakerStation] | ShakerStation | None = None,
        shaker_inventory: ShakerInventory | None = None,
    ) -> None:
        self._device_runtime = device_runtime
        self._rack_handler = RackHandler(device_runtime, tube_racks, rack_velocity)
        self._centrifuge_handler = CentrifugeHandler(
            device_runtime,
            centrifuge_points or CentrifugePoints({}),
            velocity_percent=rack_velocity,
        )
        self._shaker_handler = ShakerHandler(
            device_runtime,
            shaker_stations or {},
            velocity_percent=rack_velocity,
            inventory=shaker_inventory,
        )
        self._user_frames = user_frames
        self._transfers = ContextVar(
            "transfers",
            default=_Transfers(self._rack_handler, self._centrifuge_handler, self._shaker_handler),
        )
        self.execution_context = execution_context
        self._vision_service = vision_service
        self._camera_runtime = camera_runtime
        self._robot_profile_id = normalize_robot_profile_id(robot_profile_id)
        # Branch workers inherit their own run's callbacks and output collector via copy_context.
        self._run_context: ContextVar[_RunContext] = ContextVar("action_engine_run")
        self._default_action_timeout_seconds = execution_settings.execution_action_timeout_seconds
        if self._default_action_timeout_seconds <= 0:
            raise ValueError("EXECUTION_ACTION_TIMEOUT_SECONDS must be positive")
        self._motion_handler_options = MotionHandlerOptions(
            arm_move_max_attempts=int(execution_settings.execution_arm_move_max_attempts),
            arm_move_retry_delay_seconds=float(
                execution_settings.execution_arm_move_retry_delay_seconds
            ),
            body_poll_interval_seconds=float(
                execution_settings.execution_body_poll_interval_seconds
            ),
        )
        self._trajectory_handler_options = TrajectoryHandlerOptions(
            poll_interval_seconds=float(
                execution_settings.execution_trajectory_poll_interval_seconds
            )
        )
        self._tapping_config_provider = device_settings.tapping_config
        self._vision_settings = vision_settings
        self._external_localization_reader = external_localization_reader
        self._handler_registry = self._create_handler_registry()

    def _create_handler_registry(self) -> ActionHandlerRegistry:
        registry = ActionHandlerRegistry()
        move_handler = MoveActionHandler(
            RobotMoveActionHandler(
                self._device_runtime,
                self.execution_context,
                self._motion_handler_options,
                self._vision_settings,
                self._external_localization_reader,
                self._user_frames,
            ),
            BodyMoveActionHandler(
                self._device_runtime,
                self._motion_handler_options,
            ),
            lambda params, context: self._transfers.get().rack(params, context),
        )
        validate_control_policy_routes(
            "move targets",
            move_handler.registered_targets,
            MOVE_CONTROL_POLICIES,
        )
        registry.register(
            ActionType.MOVE,
            move_handler,
            resolve_move_control_policy,
        )

        base_move_handler = BaseMoveActionHandler(self._device_runtime)
        validate_control_policy_routes(
            "base move modes",
            base_move_handler.registered_modes,
            BASE_MOVE_CONTROL_POLICIES,
        )
        registry.register(
            ActionType.BASE_MOVE,
            base_move_handler,
            resolve_base_move_control_policy,
        )

        manipulation_handler = create_manipulation_handler(
            self._device_runtime,
            self._tapping_config_provider,
        )
        validate_control_policy_routes(
            "manipulation executors",
            manipulation_handler.registered_executors,
            MANIPULATE_CONTROL_POLICIES,
        )
        registry.register(
            ActionType.MANIPULATE,
            manipulation_handler,
            lambda parameters: self._tool_policy(ActionType.MANIPULATE, parameters, resolve_manipulate_control_policy(parameters)),
        )
        registry.register(
            ActionType.INSPECT,
            InspectActionHandler(),
            resolve_inspect_control_policy,
        )
        registry.register(
            ActionType.WAIT,
            WaitActionHandler(),
            resolve_wait_control_policy,
        )
        registry.register(
            ActionType.CHANGE_GUN,
            ChangeToolActionHandler(self._device_runtime),
            lambda parameters: self._tool_policy(ActionType.CHANGE_GUN, parameters, resolve_change_tool_control_policy(parameters)),
        )
        registry.register(
            ActionType.VISION_CAPTURE,
            VisionCaptureActionHandler(
                self._device_runtime,
                self._vision_service,
                self._camera_runtime,
                self._capture_camera_name,
            ),
            lambda parameters: self._tool_policy(ActionType.VISION_CAPTURE, parameters, resolve_vision_capture_control_policy(parameters)),
        )
        registry.register(
            ActionType.VISION_MENISCUS,
            MeniscusActionHandler(self._device_runtime, self._vision_service.measure_meniscus, self._camera_runtime),
            resolve_meniscus_control_policy,
        )
        registry.register(
            ActionType.VISION_RELOCALIZE,
            VisionRelocalizationActionHandler(
                self._device_runtime,
                self._vision_service,
                self._camera_runtime,
                self._relocalization_camera_name,
            ),
            resolve_vision_relocalization_control_policy,
        )
        registry.register(
            ActionType.TRAJECTORY,
            TrajectoryActionHandler(
                self._device_runtime,
                self._trajectory_handler_options,
            ),
            resolve_trajectory_control_policy,
        )
        registry.register(
            ActionType.CENTRIFUGE_TRANSFER,
            lambda params, context: self._transfers.get().centrifuge(params, context),
            lambda parameters: self._tool_policy(
                ActionType.CENTRIFUGE_TRANSFER,
                parameters,
                resolve_centrifuge_control_policy(parameters),
            ),
        )
        registry.register(
            ActionType.SHAKER_TRANSFER,
            lambda params, context: self._transfers.get().shaker(params, context),
            lambda parameters: self._tool_policy(
                ActionType.SHAKER_TRANSFER,
                parameters,
                resolve_shaker_control_policy(parameters),
            ),
        )
        registry.validate_complete()
        return registry

    def _tool_policy(self, kind: ActionType, parameters: Mapping[str, Any], policy: ActionControlPolicy) -> ActionControlPolicy:
        from .end_effector_policy import resolve_tool_policy
        return resolve_tool_policy(self._device_runtime, kind, parameters, policy)

    def _capture_camera_name(self, parameters: Mapping[str, Any]) -> str:
        target = str(parameters.get("目标机械臂", "robot1")).strip().lower()
        arm = "right" if target in {"robot2", "right", "r2", "2"} else "left"
        return self._vision_settings.require_camera_for_role(
            CameraRole.ROBOT_GRASP,
            arm=arm,
        ).name

    def _relocalization_camera_name(self, parameters: Mapping[str, Any]) -> str:
        return self._vision_settings.require_camera_for_role(
            CameraRole.RELOCALIZATION,
            arm=str(parameters.get("arm", "left")),
            camera_name=str(parameters.get("camera_name", "")),
        ).name

    def prepare_task(self, plan: ExecutionPlan) -> PreparedTask:
        """Bind physical and logical claims to the very plan the worker will run."""
        self._require_plan_profile(plan)
        devices, arms, claims = self._resolve_resources(plan, include_root=True)
        if arms is not None:
            arms = {name: arm for name, arm in arms.items() if f"rack:{name}" in claims}
        shared = frozenset(
            key for key in devices
            if key == ROBOT_SYSTEM and key not in claims and claims.intersection({"arm:left", "arm:right"})
        )

        def execute(
            bound_plan: ExecutionPlan, control: ExecutionControl, callbacks: EngineCallbacks,
        ) -> EngineResult:
            # Never clear another run's localization or reuse its transfer state.
            with self.execution_context.use_branch(VisionBranch({})):
                return self._execute_run(bound_plan, control, callbacks, arms)

        return PreparedTask(devices, claims, shared, execute)

    def run(
        self,
        plan: ExecutionPlan,
        control: ExecutionControl,
        callbacks: EngineCallbacks,
    ) -> EngineResult:
        """Exclusive entry point, also used by direct engine callers."""
        self._require_plan_profile(plan)
        self.execution_context.clear()
        arms = None
        if any(identity.branch_id for identity, _ in iter_execution_steps(plan)):
            try:
                _, arms, _ = self._resolve_resources(plan)
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                return self._parallel_preflight_failure(exc)
        return self._execute_run(plan, control, callbacks, arms)

    @staticmethod
    def _parallel_preflight_failure(error: Exception) -> EngineResult:
        return EngineResult(
            success=False,
            error=f"并行执行预检失败：{error}",
            error_operation="execution.parallel.preflight",
            error_code="operation_rejected",
            outputs_complete=False,
        )

    def _execute_run(
        self,
        plan: ExecutionPlan,
        control: ExecutionControl,
        callbacks: EngineCallbacks,
        arms: Mapping[str, str] | None,
    ) -> EngineResult:
        identities = {identity.path: identity for identity, _item in iter_execution_steps(plan)}
        state = _RunContext(callbacks, OutputCollector())
        transfers = self._transfers.get().branch()
        run_token = self._run_context.set(state)
        transfer_token = self._transfers.set(transfers)
        try:
            if arms is not None:
                try:
                    transfers.rack.begin_parallel_run(arms)
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                    return self._parallel_preflight_failure(exc)
            try:
                transfers.shaker.begin_run(plan)
            except (ValueError, OSError, sqlite3.Error) as exc:
                return EngineResult(
                    success=False,
                    error=f"振荡仪库存预检失败：{exc}",
                    error_operation="shaker.transfer",
                    error_code="operation_rejected",
                    outputs_complete=False,
                )
            result = self._execute_sequence(
                plan.root,
                control,
                identities,
                path="root",
            )
            if result.success and transfers.rack.current is not None:
                result = EngineResult(
                    success=False,
                    error="试管架孔位未完成，请核对现场库存",
                    error_operation="rack.step",
                    error_code="operation_rejected",
                )
            if result.success and transfers.shaker.current is not None:
                result = EngineResult(
                    success=False,
                    error="振荡仪取放未完成，请核对现场库存",
                    error_operation="shaker.transfer",
                    error_code="operation_rejected",
                )
            return replace(
                result, outputs=state.outputs.snapshot(), outputs_complete=result.success
            )
        finally:
            self._transfers.reset(transfer_token)
            self._run_context.reset(run_token)
            transfers.close()

    def required_resources(
        self,
        plan: ExecutionPlan,
    ) -> tuple[str, ...]:
        """Resolve leases and reject conflicting parallel branches."""
        self._require_plan_profile(plan)
        return self._resolve_resources(plan)[0]

    def _resolve_resources(
        self, plan: ExecutionPlan, *, include_root: bool = False,
    ) -> tuple[tuple[str, ...], Mapping[str, str] | None, frozenset[str]]:
        physical: dict[str, None] = {}
        arms: Mapping[str, str] | None = None
        independent = ROBOT_SYSTEM in self._device_runtime.find_by_capability(
            DeviceCapability.PARALLEL_ARM_MOTION
        )

        def resolve(action: ActionDefinition) -> tuple[str, ...]:
            policy = self._handler_registry.control_policy(action.type, action.parameters)
            physical.update(dict.fromkeys(policy.device_ids))
            # Only the logical claim splits. Hardware readiness and stop
            # targets always address the full controller.
            if independent:
                return tuple(key for key in policy.device_ids if key != ROBOT_SYSTEM)
            return policy.device_ids

        def read_arms() -> Mapping[str, str]:
            nonlocal arms
            racks = self._rack_handler.racks
            arms = racks.station_arms() if racks is not None else {}
            return arms

        conflicts, claims = ParallelResourceValidator(
            rack_arms_reader=read_arms,
            require_rack_arm=True,
            extra_claims=resolve,
        ).analyze(plan.root, include_root=include_root)
        if conflicts:
            first = conflicts[0]
            raise ParallelResourceConflictError(
                first.parallel_id, first.resource_id, first.branch_ids, first.message
            )
        check_parallel_transfers(plan)
        return tuple(physical), arms, claims

    def _require_plan_profile(self, plan: ExecutionPlan) -> None:
        for _identity, item in iter_execution_steps(plan):
            declared = item.definition.robot_profile_id
            if declared != self._robot_profile_id:
                raise ValueError(
                    "execution action belongs to Robot Profile "
                    f"{declared!r}; active profile is {self._robot_profile_id!r}"
                )

    def _execute_sequence(
        self,
        sequence: ExecutionSequence,
        control: ExecutionControl,
        identities: dict[str, ExecutionStepIdentity],
        *,
        path: str,
    ) -> EngineResult:
        for index, node in enumerate(sequence.children):
            if not control.wait_if_paused():
                return EngineResult(success=False, cancelled=True)
            result = self._execute_node(
                node,
                control,
                identities,
                path=f"{path}/{index}",
            )
            if not result.success:
                return result
        return EngineResult(success=True)

    def _execute_node(
        self,
        node: ExecutionNode,
        control: ExecutionControl,
        identities: dict[str, ExecutionStepIdentity],
        *,
        path: str,
    ) -> EngineResult:
        if isinstance(node, ExecutionAction):
            return self._execute_plan_action(node.item, control, identities[path])
        if isinstance(node, ExecutionLoop):
            for iteration in range(1, node.repeat_count + 1):
                self._on_loop_progress(node.loop_id, iteration, node.repeat_count)
                result = self._execute_sequence(
                    node.body,
                    control,
                    identities,
                    path=f"{path}/iteration/{iteration}",
                )
                if not result.success:
                    return result
            return EngineResult(success=True)
        if isinstance(node, ExecutionSubworkflow):
            return self._execute_sequence(
                node.body,
                control,
                identities,
                path=f"{path}/subworkflow/{node.subworkflow_id}",
            )
        return self._execute_parallel(node, control, identities, path=path)

    def _execute_plan_action(
        self,
        item: SequenceItem,
        control: ExecutionControl,
        identity: ExecutionStepIdentity,
    ) -> EngineResult:
        if control.cancel_requested:
            return EngineResult(success=False, cancelled=True)
        try:
            policy = self._handler_registry.control_policy(
                item.definition.type,
                item.definition.parameters,
            )
            item.status = SequenceItemStatus.RUNNING
            self._on_step_started(identity, item, policy)
            result = self._execute_action(item, control, policy)
            if result.successful:
                try:
                    self._run_context.get().outputs.add(item.output, result.outputs, identity)
                except ValueError as error:
                    failure = ActionHandlerResult.failed(ActionResultCode.INVALID_OUTPUT, str(error), operation="action.output")
                    item.status = SequenceItemStatus.FAILED
                    self._on_step_failed(identity, item, failure)
                    return _engine_failure(failure)
                item.status = SequenceItemStatus.SUCCESS
                self._on_step_completed(identity, item)
                return EngineResult(success=True)
            if self._reset_if_cancelled(control, item):
                return EngineResult(success=False, cancelled=True)
            item.status = SequenceItemStatus.FAILED
            self._on_step_failed(identity, item, result)
            return _engine_failure(result)
        except ActionCancelledError:
            item.status = SequenceItemStatus.PENDING
            return EngineResult(success=False, cancelled=True)
        except Exception as exc:
            item.status = SequenceItemStatus.FAILED
            failure = ActionHandlerResult.failed(
                ActionResultCode.INTERNAL_ERROR,
                f"执行异常: {exc}",
                operation=self._RUN_STEP_OPERATION,
            )
            self._on_step_failed(identity, item, failure)
            return _engine_failure(failure)

    def _execute_parallel(
        self,
        node: ExecutionParallel,
        control: ExecutionControl,
        identities: dict[str, ExecutionStepIdentity],
        *,
        path: str,
    ) -> EngineResult:
        # Signal siblings from the failing worker, without waiting for the
        # coordinator to finish dispatching or publishing branch events.
        group = control.child()
        vision = {branch.branch_id: self.execution_context.fork() for branch in node.branches}
        parent_transfers = self._transfers.get()
        results: dict[str, EngineResult] = {}

        def run_branch(branch: ExecutionBranch) -> EngineResult:
            transfers = parent_transfers.branch()
            token = self._transfers.set(transfers)
            try:
                with self.execution_context.use_branch(vision[branch.branch_id]):
                    result = self._execute_sequence(
                        branch.body, group, identities,
                        path=f"{path}/branch/{branch.branch_id}",
                    )
                    if result.success and (pending := transfers.unfinished()):
                        result = EngineResult(
                            success=False,
                            error=f"并行分支中的{pending}取放未完成，请核对现场",
                            error_operation="execution.parallel.branch",
                            error_code="operation_rejected",
                        )
                    if not result.success:
                        group.cancel()
                    return result
            except Exception:
                group.cancel()
                raise
            finally:
                self._transfers.reset(token)
                transfers.close()

        with ThreadPoolExecutor(
            max_workers=len(node.branches),
            thread_name_prefix=f"ExecutionBranch-{node.parallel_id[:8]}",
        ) as executor:
            futures = {}
            for branch in node.branches:
                self._on_parallel_branch(node.parallel_id, branch.branch_id, "started")
                # A separate context preserves the run's log correlation on
                # worker threads without sharing branch-local writes.
                future = executor.submit(copy_context().run, run_branch, branch)
                futures[future] = branch.branch_id
            for future in as_completed(futures):
                branch_id = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    group.cancel()
                    result = EngineResult(
                        success=False,
                        error=f"并行分支执行异常: {exc}",
                        error_code=ActionResultCode.INTERNAL_ERROR.value,
                        error_operation="execution.parallel.branch",
                    )
                results[branch_id] = result
                state = (
                    "completed"
                    if result.success
                    else ("cancelled" if result.cancelled else "failed")
                )
                self._on_parallel_branch(
                    node.parallel_id,
                    branch_id,
                    state,
                    result.error,
                )
        if control.cancel_requested:
            return EngineResult(success=False, cancelled=True)
        failures = [
            results[branch.branch_id]
            for branch in node.branches
            if not results[branch.branch_id].success and not results[branch.branch_id].cancelled
        ]
        if failures:
            return failures[0]
        if any(result.cancelled for result in results.values()):
            return EngineResult(success=False, cancelled=True)
        for snapshot in vision.values():
            self.execution_context.merge(snapshot)
        return EngineResult(success=True)

    def _required_callbacks(self) -> EngineCallbacks:
        return self._run_context.get().callbacks

    def _on_step_started(
        self,
        identity: ExecutionStepIdentity,
        item: SequenceItem,
        control_policy: ActionControlPolicy,
    ) -> None:
        self._required_callbacks().on_step_started(
            identity,
            item,
            control_policy,
        )

    def _on_step_completed(
        self,
        identity: ExecutionStepIdentity,
        item: SequenceItem,
    ) -> None:
        self._required_callbacks().on_step_completed(identity, item)

    def _on_step_failed(
        self,
        identity: ExecutionStepIdentity,
        item: SequenceItem,
        failure: ActionHandlerResult,
    ) -> None:
        self._required_callbacks().on_step_failed(identity, item, failure)

    def _on_loop_progress(
        self,
        loop_uuid: str,
        current_iteration: int,
        total_iterations: int,
    ) -> None:
        self._required_callbacks().on_loop_progress(
            loop_uuid,
            current_iteration,
            total_iterations,
        )

    def _on_parallel_branch(
        self,
        parallel_id: str,
        branch_id: str,
        state: str,
        error: str = "",
    ) -> None:
        self._required_callbacks().on_parallel_branch(
            parallel_id,
            branch_id,
            state,
            error,
        )

    def _on_log(self, message: str, level: str = "info") -> None:
        self._required_callbacks().on_log(message, level)

    @staticmethod
    def _reset_cancelled_item(item: SequenceItem) -> None:
        item.status = SequenceItemStatus.PENDING

    @classmethod
    def _reset_if_cancelled(
        cls,
        control: ExecutionControl,
        item: SequenceItem,
    ) -> bool:
        if not control.cancel_requested:
            return False
        cls._reset_cancelled_item(item)
        return True

    # ------------------------------------------------------------------
    # 动作分发（与 execution.py 逻辑一致）
    # ------------------------------------------------------------------

    def _execute_action(
        self,
        item: SequenceItem,
        control: ExecutionControl,
        control_policy: ActionControlPolicy,
    ) -> ActionHandlerResult:
        definition = item.definition
        params = definition.parameters

        self._on_log(f"正在执行: {definition.name}")
        self._on_log(f"参数: {params}")

        try:
            timeout_seconds = float(
                params.get(
                    "timeout_seconds",
                    self._default_action_timeout_seconds,
                )
            )
            context = ActionExecutionContext(
                action_name=definition.name,
                control=control,
                timeout_seconds=timeout_seconds,
                log=self._on_log,
            )
        except (TypeError, ValueError) as exc:
            message = f"动作超时配置无效: {exc}"
            self._on_log(message, "error")
            return ActionHandlerResult.failed(
                ActionResultCode.INVALID_PARAMETERS,
                message,
                operation=self._TIMEOUT_CONFIGURATION_OPERATION,
            )

        policy_failure = self._validate_control_policy(control_policy)
        if policy_failure is not None:
            self._on_log(policy_failure.message, "error")
            return policy_failure

        try:
            return self._handler_registry.execute(
                definition.type,
                params,
                context,
            )
        except ActionCancelledError:
            self._on_log(f"动作已取消: {definition.name}")
            raise
        except ActionTimeoutError as exc:
            message = str(exc)
            self._on_log(message, "error")
            return ActionHandlerResult.failed(
                ActionResultCode.ACTION_TIMEOUT,
                message,
                operation=self._ACTION_OPERATION,
            )
        except OutputDataError as exc:
            return ActionHandlerResult.failed(ActionResultCode.INVALID_OUTPUT, str(exc), operation="action.output")
        except Exception as exc:
            message = f"执行错误: {exc}"
            self._on_log(message, "error")
            return ActionHandlerResult.failed(
                ActionResultCode.INTERNAL_ERROR,
                message,
                operation=self._ACTION_OPERATION,
            )

    def _validate_control_policy(
        self,
        policy: ActionControlPolicy,
    ) -> ActionHandlerResult | None:
        for target in policy.stop_targets:
            try:
                declared_modes = self._device_runtime.declared_stop_modes(target.device_id)
            except DeviceNotRegisteredError as exc:
                return ActionHandlerResult.failed(
                    ActionResultCode.CONTROL_POLICY_MISMATCH,
                    f"动作控制策略引用了未注册的停止设备: {target.device_id}: {exc}",
                    operation=self._CONTROL_POLICY_OPERATION,
                    device_id=target.device_id,
                )

            missing_modes = target.required_modes - declared_modes
            if not missing_modes:
                continue
            missing_values = ", ".join(
                mode.value
                for mode in sorted(
                    missing_modes,
                    key=lambda item: item.value,
                )
            )
            return ActionHandlerResult.failed(
                ActionResultCode.CONTROL_POLICY_MISMATCH,
                (
                    "设备停止能力不满足动作控制策略: "
                    f"{target.device_id} 缺少 {missing_values}；"
                    "当前机器人 Provider 必须通过公共驱动接口实现并声明这些停止能力，"
                    "不能通过关闭安全预检继续执行"
                ),
                operation=self._CONTROL_POLICY_OPERATION,
                device_id=target.device_id,
            )
        return None


def _engine_failure(failure: ActionHandlerResult) -> EngineResult:
    return EngineResult(
        success=False,
        error=failure.message,
        error_code=failure.code.value,
        error_operation=failure.operation,
        error_device_id=failure.device_id,
        error_category=failure.error_category,
        raw_error_code=failure.raw_error_code,
    )
