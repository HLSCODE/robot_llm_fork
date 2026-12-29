from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from ..devices import (
    ArmId,
    ArmState,
    ArmStateReader,
    ArmTelemetryReader,
    DeviceOperationError,
    DeviceRuntime,
    DigitalOutputs,
    JointVector,
    ResourceArbiter,
    ResourceLease,
    RobotTeleoperation,
    StopMode,
    TrajectoryRecorder,
    TrajectoryRecordingDevice,
    TrajectoryPlayback,
    TrajectoryRecordingResult,
)
from ..devices.runtime.errors import normalize_device_error
from ..devices.runtime.contracts import RackCalibration
from ..configuration.settings import ApplicationSettings
from ..devices.runtime.ids import RELAY_BANK, ROBOT_SYSTEM
from ..execution import (
    ExecutionHandle,
    ExecutionListener,
    ExecutionManager,
    ExecutionSnapshot,
)
from ..domain.execution_plan import ExecutionPlan, iter_execution_steps
from ..domain.robot_profile import normalize_robot_profile_id
from ..domain.models import SequenceEntry
from ..domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from ..llm import LLMRegistry
from ..persistence.trajectory_storage import TrajectoryStorage
from .camera_access import CameraAccessService
from ..vision.service import VisionService
from .command_runtime import CommandRuntime
from .composition import CompositionService
from .safety import SafetyService
from .external_localization import ExternalLocalizationService
from .teleoperation import TeleoperationService
from .workflow_editing import WorkflowEditingSession
from .workflow_compiler import WorkflowCompiler
from .workflow_preflight import WorkflowPreflightService
from .saved_tasks import SavedTaskService
from .shaker_choices import ShakerChoices
from .teaching import TeachingService

if TYPE_CHECKING:
    from .data_collection import DataCollectionService
    from ..persistence.hole_inventory import ShakerInventory
    from ..persistence.tube_racks import TubeRacks
    from ..persistence.user_frames import UserFrames


_ResultT = TypeVar("_ResultT")


def _device_operation(
    device_id: str,
    operation: str,
    callback: Callable[[], _ResultT],
) -> _ResultT:
    try:
        return callback()
    except DeviceOperationError:
        raise
    except Exception as exc:
        raise normalize_device_error(
            exc,
            device_id=device_id,
            operation=operation,
        ) from exc


class ExecutionService:
    """Application entry for every sequence execution source."""

    def __init__(
        self,
        manager: ExecutionManager,
        *,
        robot_profile_id: str = "unscoped",
    ) -> None:
        self._manager = manager
        self._robot_profile_id = normalize_robot_profile_id(robot_profile_id)

    def start(
        self,
        plan: ExecutionPlan,
        *,
        origin: str,
        listener: ExecutionListener | None = None,
        saved_task: bool = False,
    ) -> ExecutionHandle:
        self._assign_unscoped_profile(plan)
        return self._manager.submit(
            plan,
            origin=origin,
            listener=listener,
            saved_task=saved_task,
        )

    def check_saved_task(self, plan: ExecutionPlan) -> tuple[str, ...]:
        self._assign_unscoped_profile(plan)
        return self._manager.check_saved_task(plan)

    def start_entries(
        self,
        entries: Sequence[SequenceEntry],
        *,
        origin: str,
        listener: ExecutionListener | None = None,
    ) -> ExecutionHandle:
        return self.start(
            ExecutionPlan.from_entries(entries),
            origin=origin,
            listener=listener,
        )

    def required_resources(
        self,
        plan: ExecutionPlan,
    ) -> tuple[str, ...]:
        """Resolve resources for a non-reserving UI preflight check."""
        self._assign_unscoped_profile(plan)
        return self._manager.required_resources(plan)

    def _assign_unscoped_profile(self, plan: ExecutionPlan) -> None:
        for _identity, item in iter_execution_steps(plan):
            if item.definition.robot_profile_id == "unscoped":
                item.definition.robot_profile_id = self._robot_profile_id

    def required_resources_for_entries(
        self,
        entries: Sequence[SequenceEntry],
    ) -> tuple[str, ...]:
        return self.required_resources(ExecutionPlan.from_entries(entries))

    def pause(self) -> str:
        return self._manager.pause()

    def resume(self) -> str:
        return self._manager.resume()

    def cancel(self) -> None:
        self._manager.cancel()

    def cancel_one(self) -> None:
        self._manager.cancel_one()

    def snapshot(self) -> ExecutionSnapshot:
        return self._manager.snapshot()

    def subscribe_state_changes(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a thread-safe wake-up callback; read snapshot() on the receiving thread."""
        return self._manager.subscribe_state_changes(listener)

    def wait(self, timeout: float | None = None) -> ExecutionSnapshot:
        return self._manager.wait(timeout=timeout)


class DeviceManagementService:
    """Application entry for device lifecycle and status."""

    def __init__(
        self,
        runtime: DeviceRuntime,
        resources: ResourceArbiter,
        safety: SafetyService,
        *,
        availability_providers: Mapping[str, Callable[[], bool]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._resources = resources
        self._safety = safety
        self._availability_providers = dict(availability_providers or {})

    def initialize(self, device_id: str) -> dict[str, Any]:
        with self._lifecycle_lease("initialize", (device_id,)):
            _device_operation(
                device_id,
                "device.initialize",
                lambda: self._runtime.initialize(device_id),
            )
            return self._snapshot_dict(device_id)

    def initialize_many(
        self,
        device_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        selected = tuple(dict.fromkeys(device_ids))
        if not selected:
            return {}
        with self._lifecycle_lease("initialize-many", selected):
            for device_id in selected:
                _device_operation(
                    device_id,
                    "device.initialize",
                    partial(self._runtime.initialize, device_id),
                )
            return {
                device_id: self._snapshot_dict(device_id)
                for device_id in selected
            }

    def status(self) -> dict[str, dict[str, Any]]:
        return {
            snapshot.device_id: {
                "state": snapshot.state.value,
                "ready": snapshot.ready,
                "available": self._is_available(snapshot.device_id, snapshot.ready),
                "capabilities": [
                    capability.value for capability in snapshot.capabilities
                ],
                "error": snapshot.error,
                "error_category": snapshot.error_category,
                "raw_error_code": snapshot.raw_error_code,
            }
            for snapshot in self._runtime.snapshots()
        }

    def is_ready(self, device_id: str) -> bool:
        """Return whether a registered device is ready without exposing it."""
        return self._runtime.snapshot(device_id).ready

    def shutdown_all(self, timeout: float = 10.0) -> dict[str, str]:
        """Stop execution and close devices without resetting the pipette on exit."""
        report = self._safety.stop(
            StopMode.CONTROLLED,
            wait_timeout_seconds=timeout,
        )
        if report.execution_after.active:
            raise TimeoutError(
                "execution did not stop before device shutdown"
            )
        errors = {
            f"safety:{index}": error
            for index, error in enumerate(report.errors, start=1)
        }
        device_ids = self._runtime.registered_device_ids()
        with self._lifecycle_lease("shutdown", device_ids):
            errors.update(self._runtime.shutdown_all())
        return errors

    def _lifecycle_lease(
        self,
        operation: str,
        device_ids: Sequence[str],
    ) -> ResourceLease:
        return self._resources.acquire(
            owner_id=f"device-lifecycle:{operation}:{uuid4().hex}",
            resources=tuple(device_ids),
        )

    def _snapshot_dict(self, device_id: str) -> dict[str, Any]:
        snapshot = self._runtime.snapshot(device_id)
        return {
            "state": snapshot.state.value,
            "ready": snapshot.ready,
            "available": self._is_available(device_id, snapshot.ready),
            "capabilities": [
                capability.value for capability in snapshot.capabilities
            ],
            "error": snapshot.error,
            "error_category": snapshot.error_category,
            "raw_error_code": snapshot.raw_error_code,
        }

    def _is_available(self, device_id: str, runtime_ready: bool) -> bool:
        provider = self._availability_providers.get(device_id)
        return runtime_ready if provider is None else provider()


class ManualControlService:
    """Typed direct-control use cases that still obey resource ownership."""

    def __init__(
        self,
        runtime: DeviceRuntime,
        resources: ResourceArbiter,
    ) -> None:
        self._runtime = runtime
        self._resources = resources
        from .end_effectors import EndEffectorService
        self.end_effectors = EndEffectorService(runtime, resources)
        self.teaching = TeachingService(runtime, resources)

    def set_gripper(
        self,
        arm: str,
        *,
        opened: bool | None = None,
        position: int | None = None,
        tool_id: str = "",
        closure_percent: float | None = None,
    ) -> bool:
        if opened is None and position is None and closure_percent is None:
            raise ValueError("opened or position is required")
        self.end_effectors.set_gripper(arm, tool_id=tool_id, opened=opened, position=position, closure_percent=closure_percent)
        return True

    def set_relay(self, channel: int, enabled: bool) -> None:
        with self._lease(RELAY_BANK, "relay"):
            _device_operation(
                RELAY_BANK,
                "relay.set_channel",
                lambda: self._runtime.require(
                    RELAY_BANK,
                    DigitalOutputs,
                ).set_channel(channel, enabled),
            )

    def initialize_pipette(self, *, arm: str | None = None, tool_id: str = "") -> bool:
        routing = self.end_effectors.routing
        target = routing.resolve("pipette", arm=arm, tool_id=tool_id)
        return self.end_effectors.operate(target, "pipette.initialize", lambda: routing.initialize_pipette(target))

    def eject_pipette_tip(self, *, arm: str | None = None, tool_id: str = "") -> bool:
        routing = self.end_effectors.routing
        target = routing.resolve("pipette", arm=arm, tool_id=tool_id)
        return self.end_effectors.operate(target, "pipette.eject_tip", lambda: routing.device(target).eject_tip())

    def initialize_teleoperation(
        self,
        arm: str,
        joints: list[float],
    ) -> bool:
        arm_id = ArmId.parse(arm)
        with self._lease(ROBOT_SYSTEM, "teleop-initialize"):
            return _device_operation(
                ROBOT_SYSTEM,
                "robot_system.initialize_teleoperation",
                lambda: self._initialize_teleoperation(
                    arm_id,
                    joints,
                ),
            )

    def _initialize_teleoperation(
        self,
        arm_id: ArmId,
        joints: list[float],
    ) -> bool:
        teleoperation = self._runtime.require(
            ROBOT_SYSTEM,
            RobotTeleoperation,
        )
        teleoperation.initialize_teleoperation(
            arm_id,
            JointVector.from_iterable(joints),
        )
        return True

    def _lease(
        self,
        resource_id: str,
        operation: str,
    ) -> ResourceLease:
        owner_id = f"manual:{operation}:{uuid4().hex}"
        return self._resources.acquire(owner_id, (resource_id,))


class RobotQueryService:
    """Read normalized robot state without exposing a vendor SDK object."""

    def __init__(self, runtime: DeviceRuntime) -> None:
        self._runtime = runtime

    def state_reader(self) -> ArmStateReader:
        """Return the normalized read capability for a read-only session."""
        return self._runtime.require(ROBOT_SYSTEM, ArmStateReader)

    def telemetry_reader(self) -> ArmTelemetryReader:
        """Return timestamped telemetry for data acquisition."""
        return self._runtime.require(ROBOT_SYSTEM, ArmTelemetryReader)

    def read_state(self, arm: str | ArmId) -> ArmState:
        return _device_operation(
            ROBOT_SYSTEM,
            "robot_system.read_arm_state",
            lambda: self.state_reader().read_arm_state(_arm_id(arm)),
        )

    def try_read_state(self, arm: str | ArmId) -> ArmState | None:
        reader = self._runtime.get_if_ready(ROBOT_SYSTEM)
        if reader is None or not isinstance(reader, ArmStateReader):
            return None
        return reader.try_read_arm_state(_arm_id(arm))

    def _rack_reader(self) -> RackCalibration:
        reader = self._runtime.get_if_ready(ROBOT_SYSTEM)
        if not isinstance(reader, RackCalibration):
            raise RuntimeError("请先初始化支持试管架七轴示教的机械臂")
        return reader

    def read_rack_corner(self, arm: str) -> ArmState:
        side = _arm_id(arm)
        state = self._rack_reader().read_rack_corner(side)
        if (state.arm != side or state.device_error_code or state.joints is None
                or len(state.joints.positions_deg) != 7):
            raise ValueError("未能获取对应机械臂的完整七轴示教数据")
        return state

    def check_rack_calibration(
        self, geometry: FourCornerRackGeometry, calibration: RackJointCalibration,
    ) -> None:
        self._rack_reader().check_rack_calibration(geometry, calibration)


class TrajectoryTeachingService:
    """Own the robot lease for one drag-teaching session."""

    def __init__(
        self,
        runtime: DeviceRuntime,
        resources: ResourceArbiter,
        storage: TrajectoryStorage,
    ) -> None:
        self._runtime = runtime
        self._resources = resources
        self._storage = storage
        self._lease: ResourceLease | None = None
        self._arm: ArmId | None = None
        self._recorder: TrajectoryRecorder | None = None
        self._lock = RLock()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._lease is not None

    def start(self, arm: str | ArmId) -> None:
        arm_id = _arm_id(arm)
        with self._lock:
            if self._lease is not None:
                raise RuntimeError("trajectory teaching is already active")
            lease = self._resources.acquire(
                f"trajectory-teaching:{arm_id.value}",
                (ROBOT_SYSTEM,),
            )
            try:
                device = self._runtime.require(ROBOT_SYSTEM, TrajectoryRecordingDevice)
                recorder = device.trajectory_recorder
                _device_operation(
                    ROBOT_SYSTEM,
                    "trajectory.start_drag_teaching",
                    lambda: recorder.start(arm_id),
                )
            except Exception:
                lease.release()
                raise
            self._lease = lease
            self._arm = arm_id
            self._recorder = recorder

    @property
    def scope_description(self) -> str:
        with self._lock:
            return self._recorder.scope_description if self._recorder else ""

    @property
    def supports_playback(self) -> bool:
        from ..devices import BlockingTrajectoryPlayback

        return isinstance(
            self._runtime.get_if_ready(ROBOT_SYSTEM),
            (TrajectoryPlayback, BlockingTrajectoryPlayback),
        )

    def trajectory_directory(self, arm: str | ArmId) -> Path:
        return self._storage.directory_for(_arm_id(arm).value)

    def import_trajectory(self, arm: str | ArmId, source: str | Path) -> Path:
        return self._storage.import_file(_arm_id(arm).value, Path(source))

    def stop_and_save(self) -> TrajectoryRecordingResult:
        with self._lock:
            arm, lease = self._required_session_unlocked()
            path = self._storage.next_recording_path(arm.value)
            assert self._recorder is not None
            recorder = self._recorder
            result = _device_operation(
                ROBOT_SYSTEM, "trajectory.save",
                lambda: recorder.finish(arm, path),
            )
            self._arm = None
            self._lease = None
            self._recorder = None
            lease.release()
            return result

    def cancel(self, *, restore_mode: bool = True) -> None:
        with self._lock:
            if self._lease is None or self._arm is None:
                return
            arm = self._arm
            lease = self._lease
            assert self._recorder is not None
            recorder = self._recorder
            from uuid import uuid4
            recovery = self._storage.root / "recovery" / uuid4().hex
            _device_operation(
                ROBOT_SYSTEM, "trajectory.cancel",
                lambda: recorder.cancel(arm, recovery, restore_mode=restore_mode),
            )
            self._arm = None
            self._lease = None
            self._recorder = None
            lease.release()

    def release_after_safety_stop(self) -> None:
        """Release ownership after the robot adapter already accepted a stop."""
        self.cancel(restore_mode=False)

    def _required_session_unlocked(
        self,
    ) -> tuple[ArmId, ResourceLease]:
        if self._arm is None or self._lease is None:
            raise RuntimeError("trajectory teaching is not active")
        return self._arm, self._lease


def _arm_id(arm: str | ArmId) -> ArmId:
    return arm if isinstance(arm, ArmId) else ArmId.parse(arm)


@dataclass(frozen=True, slots=True)
class ApplicationServices:
    user_frames: UserFrames
    racks: TubeRacks
    shaker_choices: ShakerChoices
    shaker_inventory: ShakerInventory
    camera_access: CameraAccessService
    vision: VisionService
    external_localization: ExternalLocalizationService
    composition: CompositionService
    workflow_editing: WorkflowEditingSession
    data_collection: DataCollectionService
    execution: ExecutionService
    workflow_compiler: WorkflowCompiler
    workflow_preflight: WorkflowPreflightService
    saved_tasks: SavedTaskService
    devices: DeviceManagementService
    manual_control: ManualControlService
    teleoperation: TeleoperationService
    robot_query: RobotQueryService
    trajectory_teaching: TrajectoryTeachingService
    safety: SafetyService
    commands: CommandRuntime
    llm: LLMRegistry
    resources: ResourceArbiter
    simulation: bool
    settings: ApplicationSettings
