from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ...domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from .arm_models import (
    ArmId,
    ArmState,
    ArmTelemetry,
    CartesianPose,
    JointVector,
    MotionMode,
    MotionOptions,
    TrajectorySaveResult,
    TrajectoryRecordingResult,
)
from .camera_models import DepthCameraFrame
from .models import StopMode
from .sensor_models import BalanceReading


@runtime_checkable
class CloseableDevice(Protocol):
    def close(self) -> None: ...


@runtime_checkable
class StoppableDevice(Protocol):
    @property
    def supported_stop_modes(self) -> frozenset[StopMode]: ...

    def stop(self, mode: StopMode) -> None: ...


@runtime_checkable
class StandstillCheck(Protocol):
    """Confirm all arms are stationary from fresh controller feedback."""

    def confirm_standstill(self) -> bool: ...


@runtime_checkable
class TeachingStandstillCheck(Protocol):
    """Confirm all arms are stationary, accounting for which arm was taught."""

    def confirm_teaching_standstill(self, arm: ArmId) -> bool: ...


@runtime_checkable
class ArmMotion(Protocol):
    def move_to_pose(
        self,
        arm: ArmId,
        pose: CartesianPose,
        mode: MotionMode,
        options: MotionOptions | None = None,
        *,
        velocity_percent: int | None = None,
    ) -> None: ...


@runtime_checkable
class ArmJointMotion(Protocol):
    """Explicit joint-angle target, separate from Cartesian interpolation mode."""

    def move_to_joints(
        self, arm: ArmId, joints: JointVector, options: MotionOptions | None = None,
        *, velocity_percent: int | None = None,
    ) -> None: ...


class PreparedRackMotion(Protocol):
    def __call__(
        self, stage: str, velocity_override: int | None,
        checkpoint: Callable[[], None], stop_requested: Callable[[], bool],
    ) -> None: ...


@runtime_checkable
class RackCalibration(Protocol):
    """Read and verify rack teaching without submitting motion."""

    def read_rack_corner(self, arm: ArmId) -> ArmState: ...

    def check_rack_calibration(
        self, geometry: FourCornerRackGeometry, calibration: RackJointCalibration,
    ) -> None: ...


@runtime_checkable
class RackMotion(Protocol):
    """Preflight the three stages before submitting any part of the approach."""

    def check_rack_feedback(self, arm: ArmId) -> None: ...

    def prepare_rack_motion(
        self, geometry: FourCornerRackGeometry, calibration: RackJointCalibration,
        index: int, velocity_percent: int,
        *, picking: bool = False, stop_requested: Callable[[], bool] | None = None,
    ) -> PreparedRackMotion: ...


@runtime_checkable
class ArmStateReader(Protocol):
    def read_arm_state(self, arm: ArmId) -> ArmState: ...
    def try_read_arm_state(self, arm: ArmId) -> ArmState | None: ...


@runtime_checkable
class ArmTelemetryReader(Protocol):
    def read_arm_telemetry(self, arm: ArmId) -> ArmTelemetry: ...
    def try_read_arm_telemetry(self, arm: ArmId) -> ArmTelemetry | None: ...


@runtime_checkable
class GripperControl(Protocol):
    def open_gripper(self, arm: ArmId) -> None: ...
    def close_gripper(self, arm: ArmId) -> None: ...
    def move_gripper(self, arm: ArmId, position: int) -> None: ...


@runtime_checkable
class PercentGripperControl(Protocol):
    """Independent bus grippers: 0 = open, 100 = closed."""

    def move_percent(self, station: int, percent: float) -> None: ...


@runtime_checkable
class RobotTeleoperation(Protocol):
    def follow_joints(
        self,
        arm: ArmId,
        joints: JointVector,
        *,
        follow: bool,
        trajectory_mode: int,
    ) -> None: ...

    def initialize_teleoperation(
        self,
        arm: ArmId,
        joints: JointVector,
        *,
        velocity: int = 10,
        radius: int = 0,
        connect: int = 0,
        block: int = 1,
    ) -> None: ...


@runtime_checkable
class TrajectoryRecorder(Protocol):
    """Vendor-owned recording lifecycle; target is allocated by the application."""

    @property
    def scope_description(self) -> str: ...

    def start(self, arm: ArmId) -> None: ...
    def finish(self, arm: ArmId, target: Path) -> TrajectoryRecordingResult: ...
    def cancel(self, arm: ArmId, recovery_directory: Path, *, restore_mode: bool = True) -> None: ...


@runtime_checkable
class TrajectoryRecordingDevice(Protocol):
    @property
    def trajectory_recorder(self) -> TrajectoryRecorder: ...


@runtime_checkable
class BlockingTrajectoryPlayback(Protocol):
    """Return only after completion; interruption and failure must raise."""

    def execute_trajectory(self, arm: ArmId, path: str | Path) -> None: ...


@runtime_checkable
class TrajectoryPlayback(Protocol):
    def send_trajectory(self, arm: ArmId, path: str | Path) -> None: ...
    def is_trajectory_complete(self, arm: ArmId) -> bool: ...


@runtime_checkable
class TrajectoryControl(Protocol):
    def start_drag_teaching(self, arm: ArmId) -> None: ...
    def stop_drag_teaching(self, arm: ArmId) -> None: ...
    def save_trajectory(
        self,
        arm: ArmId,
        path: str | Path,
    ) -> TrajectorySaveResult: ...
    def send_trajectory(self, arm: ArmId, path: str | Path) -> None: ...
    def is_trajectory_complete(self, arm: ArmId) -> bool: ...


@runtime_checkable
class ToolRackControl(Protocol):
    def change_tool(
        self,
        slot: int,
        *,
        attach: bool,
        eject_tool: Callable[[], bool] | None = None,
    ) -> None: ...


@runtime_checkable
class RobotSystem(
    ArmMotion,
    ArmStateReader,
    CloseableDevice,
    Protocol,
):
    """Core capabilities shared by every robot vendor adapter.

    Grippers, telemetry, teaching and trajectory playback are optional
    capabilities.  Callers must request those protocols through DeviceRuntime
    instead of assuming that every arm product provides them.
    """


@runtime_checkable
class GrippingRobotSystem(RobotSystem, GripperControl, Protocol):
    """Robot core combined with an integrated gripper capability."""


@runtime_checkable
class BodyAxis(Protocol):
    def move_to(self, position: int) -> Any: ...
    def is_reached(self) -> bool | None: ...
    def emergency_stop(self) -> Any: ...
    def close(self) -> None: ...


@runtime_checkable
class MobileBase(Protocol):
    def move_to_position(self, location_id: int, coordinate_id: int) -> bool: ...
    def move_slowly(self, x: float, y: float, angle: float) -> bool: ...
    def close(self) -> None: ...


@runtime_checkable
class NeckMotion(Protocol):
    def move_horizontal(self, pwm: int, time_ms: int | None = None) -> Any: ...
    def move_vertical(self, pwm: int, time_ms: int | None = None) -> Any: ...
    def move_both(
        self,
        horizontal_pwm: int,
        vertical_pwm: int,
        time_ms: int | None = None,
    ) -> Any: ...
    def reset(self, time_ms: int | None = None) -> Any: ...
    def close(self) -> None: ...


@runtime_checkable
class DigitalOutputs(Protocol):
    def set_channel(self, channel: int, enabled: bool) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class ToolChanger(Protocol):
    def set_locked(self, locked: bool) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class Pipette(Protocol):
    def initialize(self) -> bool: ...
    def set_absorb_speed(self, speed_ul_s: int) -> bool: ...
    def set_dispense_speed(self, speed_ul_s: int) -> bool: ...
    def absorb(self, volume_ul: int) -> bool: ...
    def dispense(self, volume_ul: int) -> bool: ...
    def dispense_all(self) -> bool: ...
    def eject_tip(self) -> bool: ...
    def close(self) -> None: ...


@runtime_checkable
class PowderDispenser(Protocol):
    def enable_all(self) -> None: ...
    def gripper_move_to(self, percent: int) -> None: ...
    def gripper_grip(self) -> None: ...
    def gripper_release(self) -> None: ...
    def lift_up(self, steps: int) -> None: ...
    def lift_down(self, steps: int) -> None: ...
    def lift_stop(self) -> None: ...
    def lift_to_dispense(self, position: int) -> None: ...
    def lift_to_safe(self, position: int) -> None: ...
    def rotation_cw(self, steps: int) -> None: ...
    def rotation_ccw(self, steps: int) -> None: ...
    def rotation_stop(self) -> None: ...
    def rotation_move_relative(self, delta_steps: int) -> None: ...
    def rotation_to_home(self, position: int) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class CameraSource(Protocol):
    @property
    def camera_count(self) -> int: ...
    @property
    def is_running(self) -> bool: ...
    def start(self) -> dict[str, Any]: ...
    def stop(self) -> None: ...
    def get_cameras_info(self) -> list[dict[str, Any]]: ...
    def get_latest_jpegs(self) -> list[tuple[str, str, bytes]]: ...


@runtime_checkable
class DepthCameraSource(CameraSource, Protocol):
    def get_latest_raw_frames(self, camera_name: str | None = None) -> Any: ...
    def get_latest_depth_frame(
        self,
        camera_name: str | None = None,
    ) -> DepthCameraFrame | None: ...


@runtime_checkable
class SelectableCameraSource(CameraSource, Protocol):
    """Camera runtime that starts only explicitly selected profiles."""

    def activate(self, camera_names: Sequence[str] = ()) -> dict[str, Any]: ...


@runtime_checkable
class BalanceReader(Protocol):
    def read_weight(self) -> BalanceReading: ...
    def close(self) -> None: ...


@runtime_checkable
class ExpressionDisplay(Protocol):
    def switch(self, expression: str | int) -> Any: ...
    def close(self) -> None: ...
