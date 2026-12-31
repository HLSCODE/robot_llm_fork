from __future__ import annotations

import math
import logging
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Protocol

from ....domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from ...runtime.contracts import PreparedRackMotion
from .feedback import describe_feedback, wait_for_standstill
from .motion_diagnostics import MotionDiagnostics

if TYPE_CHECKING:
    from .rack_execution import RackExecutor

logger = logging.getLogger(__name__)


class TianjiSdkRuntime(Protocol):
    """Small project-owned boundary around the public Tianji SDK API."""

    def initialize(self) -> None: ...

    def confirm_standstill(self, *, teaching_arm: str | None = None) -> bool: ...

    def rack_executor(self, arm: str) -> RackExecutor: ...

    def move_linear(
        self,
        arm: str,
        pose: Sequence[float],
        *,
        velocity_percent: int,
        blocking: bool,
        tolerance: float | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None: ...

    def read_state(self, arm: str) -> dict[str, object]: ...

    def move_joint_pose(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None: ...

    def move_joints(
        self, arm: str, joints: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None: ...

    def set_drag_mode(self, arm: str, *, enabled: bool) -> None: ...

    def quick_stop(self, arm: str) -> None: ...

    def emergency_stop(self) -> None: ...

    def collect_data(self) -> bool: ...

    def save_recording(self, directory: str) -> bool: ...

    def run_trajectory(self, arm: str, path: str, *, blocking: bool) -> int: ...

    def move_linear_step(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None: ...

    def close(self) -> None: ...


class TianjiRobotDriver:
    """Own one Tianji SDK 0.2 client and expose stable project primitives."""

    def __init__(
        self,
        controller_ip: str,
        *,
        subscription_interval_seconds: float,
        left_base_transform: Sequence[Sequence[float]],
        right_base_transform: Sequence[Sequence[float]],
        left_tool_transform: Sequence[Sequence[float]],
        right_tool_transform: Sequence[Sequence[float]],
        joint_limits_rad: Sequence[Sequence[float]],
        trajectory_directory: str | Path | None = None,
        rack_pvt_directory: str | Path | None = None,
        sdk_runtime: TianjiSdkRuntime | None = None,
        movej_tolerance: float = 0.01,
        movej_p_tolerance: float = 0.01,
        movel_tolerance: float = 0.02,
        movel_step_tolerance: float = 0.02,
        run_trajectory_tolerance: float = 0.01,
    ) -> None:
        if not controller_ip.strip():
            raise ValueError("Tianji controller IP must not be empty")
        if subscription_interval_seconds <= 0:
            raise ValueError("Tianji subscription interval must be positive")

        # Blocking SDK calls own one arm. Session-wide operations always
        # acquire A before B. Stop requests must never wait for a motion lock.
        self._arm_locks = {"A": RLock(), "B": RLock()}
        self._stop_lock = RLock()
        self._closed = False
        self._stop_epoch = {"A": 0, "B": 0}
        self._joint_limits = tuple(tuple(pair) for pair in joint_limits_rad)
        if len(self._joint_limits) != 7 or any(
            len(pair) != 2
            or not all(math.isfinite(value) for value in pair)
            or pair[0] >= pair[1]
            for pair in self._joint_limits
        ):
            raise ValueError("Tianji joint limits must contain seven finite min/max pairs")
        self._runtime = sdk_runtime or _OfficialTianjiSdkRuntime(
            controller_ip=controller_ip,
            subscription_interval_seconds=subscription_interval_seconds,
            left_base_transform=left_base_transform,
            right_base_transform=right_base_transform,
            left_tool_transform=left_tool_transform,
            right_tool_transform=right_tool_transform,
            joint_limits_rad=joint_limits_rad,
            trajectory_directory=trajectory_directory,
            rack_pvt_directory=rack_pvt_directory,
            movej_tolerance=movej_tolerance,
            movej_p_tolerance=movej_p_tolerance,
            movel_tolerance=movel_tolerance,
            movel_step_tolerance=movel_step_tolerance,
            run_trajectory_tolerance=run_trajectory_tolerance,
        )
        try:
            self._runtime.initialize()
            self.read_state("A")
            self.read_state("B")
        except Exception:
            try:
                self._runtime.close()
            except Exception:
                logger.exception("Failed to close Tianji SDK after initialization failure")
            self._closed = True
            raise

    def confirm_standstill(self, *, teaching_arm: str | None = None) -> bool:
        # SDK 0.2 quick_stop sends OnEMG_A/B, even when already stationary.
        # Never wait behind a pending motion to decide whether to issue it.
        left, right = self._arm_locks["A"], self._arm_locks["B"]
        if not left.acquire(blocking=False):
            return False
        try:
            if not right.acquire(blocking=False):
                return False
            try:
                self._require_open()
                if teaching_arm is None:
                    return self._runtime.confirm_standstill()
                return self._runtime.confirm_standstill(teaching_arm=teaching_arm)
            finally:
                right.release()
        finally:
            left.release()

    def check_rack_feedback(self, arm: str) -> None:
        arm = _validate_arm(arm)
        with self._arm_locks[arm]:
            self._require_open()
            self._runtime.rack_executor(arm).check_feedback()

    def read_rack_corner(self, arm: str) -> tuple[list[float], tuple[float, ...]]:
        arm = _validate_arm(arm)
        with self._arm_locks[arm]:
            self._require_open()
            return self._runtime.rack_executor(arm).read_corner()

    def check_rack_calibration(
        self, geometry: FourCornerRackGeometry, calibration: RackJointCalibration,
    ) -> None:
        arm = {"left": "A", "right": "B"}[geometry.arm]
        with self._arm_locks[arm]:
            self._require_open()
            self._runtime.rack_executor(arm).planner.check_calibration(geometry, calibration)

    def prepare_rack_motion(
        self, geometry: FourCornerRackGeometry, calibration: RackJointCalibration,
        index: int, velocity_percent: int,
        *, picking: bool = False, stop_requested: Callable[[], bool] | None = None,
    ) -> PreparedRackMotion:
        arm = {"left": "A", "right": "B"}[geometry.arm]
        epoch = self._stop_epoch[arm]
        with self._arm_locks[arm]:
            self._require_open()
            executor = self._runtime.rack_executor(arm)

            def preflight_interrupted() -> bool:
                return epoch != self._stop_epoch[arm] or (stop_requested is not None and stop_requested())

            plan = executor.prepare(
                geometry, calibration, index, velocity_percent,
                picking=picking, stop_requested=preflight_interrupted,
            )

        def run(
            stage: str, velocity_override: int | None,
            checkpoint: Callable[[], None], stop_requested: Callable[[], bool],
        ) -> None:
            if (
                velocity_override is not None
                and min(velocity_override, calibration.max_velocity_percent)
                != plan.lower.velocity_percent
            ):
                raise ValueError("同一孔位各阶段须使用预检时的速度比例")
            steps = {"到孔上方": plan.approach, "下探": (plan.lower,), "抬升": (plan.lift,)}

            def interrupted() -> bool:
                return epoch != self._stop_epoch[arm] or stop_requested()

            for step in steps[stage]:
                checkpoint()
                with self._arm_locks[arm]:
                    self._require_open()
                    if interrupted():
                        raise RuntimeError("停止或取消后试管架预检轨迹已失效")
                    executor.execute(step, interrupted, calibration.controller_acceleration_percent)

        return run

    def move_to_pose(
        self,
        arm: str,
        pose: list[float],
        *,
        linear: bool,
        velocity_percent: int,
        blocking: bool,
        cartesian_tolerance: float | None = None,
    ) -> bool:
        sdk_arm = _validate_arm(arm)
        target = _numeric_values(pose, 6, "pose")
        if not 1 <= velocity_percent <= 100:
            raise ValueError("velocity_percent must be in range 1..100")
        if cartesian_tolerance is not None and (
            not linear or isinstance(cartesian_tolerance, bool)
            or not math.isfinite(cartesian_tolerance) or cartesian_tolerance <= 0
        ):
            raise ValueError("Cartesian tolerance requires linear motion and a positive finite value")
        epoch = self._stop_epoch[sdk_arm]
        # Register joint commands before the final stop-epoch check. MoveL
        # registers in the SDK runtime, where its pose and tolerance are known.
        observer = nullcontext() if linear else self._joint_trace(sdk_arm, "MoveJ_P", velocity_percent)
        with self._arm_locks[sdk_arm], observer:
            self._require_open()
            _log_motion_request(sdk_arm, "MoveL" if linear else "MoveJ_P", target, velocity_percent, blocking)
            if epoch != self._stop_epoch[sdk_arm]:
                raise RuntimeError("停止后已取消排队的运动指令")
            if linear:
                tolerance_options = (
                    {"tolerance": cartesian_tolerance} if cartesian_tolerance is not None else {}
                )
                self._runtime.move_linear(
                    sdk_arm, target, velocity_percent=velocity_percent, blocking=blocking,
                    stop_requested=lambda: epoch != self._stop_epoch[sdk_arm],
                    **tolerance_options,
                )
            else:
                self._runtime.move_joint_pose(
                    sdk_arm, target, velocity_percent=velocity_percent, blocking=blocking,
                )
        return True

    def move_to_joints(
        self,
        arm: str,
        joints: list[float],
        *,
        velocity_percent: int,
        blocking: bool,
    ) -> None:
        target = _numeric_values(joints, 7, "joints")
        if not 1 <= velocity_percent <= 100:
            raise ValueError("velocity_percent must be in range 1..100")
        for index, (value, limits) in enumerate(zip(target, self._joint_limits, strict=True)):
            if not limits[0] <= math.radians(value) <= limits[1]:
                raise ValueError(f"Tianji joint {index + 1} target exceeds configured limits")
        arm = _validate_arm(arm)
        epoch = self._stop_epoch[arm]
        with self._arm_locks[arm], self._joint_trace(arm, "MoveJ", velocity_percent):
            self._require_open()
            _log_motion_request(arm, "MoveJ", target, velocity_percent, blocking)
            if epoch != self._stop_epoch[arm]:
                raise RuntimeError("停止后已取消排队的关节运动指令")
            self._runtime.move_joints(
                arm,
                target,
                velocity_percent=velocity_percent,
                blocking=blocking,
            )

    def _joint_trace(self, arm: str, command: str, speed: int) -> MotionDiagnostics:
        session = getattr(self._runtime, "diagnostic_session", self._runtime)
        return MotionDiagnostics(session, arm, f"{command} {speed}%")

    def quick_stop(self, arm: str) -> None:
        # Stops must remain callable while a blocking motion owns the command lock.
        arm = _validate_arm(arm)
        with self._stop_lock:
            self._require_open()
            self._stop_epoch[arm] += 1
            self._runtime.quick_stop(arm)

    def move_joint_increment(
        self,
        arm: str,
        delta_deg: list[float],
        *,
        velocity_percent: int,
        blocking: bool,
    ) -> None:
        delta = _numeric_values(delta_deg, 7, "joint increment")
        with self._arm_locks[_validate_arm(arm)]:
            current = _numeric_values(self.read_state(arm)["joints"], 7, "joints")
            self.move_to_joints(
                arm,
                [a + b for a, b in zip(current, delta, strict=True)],
                velocity_percent=velocity_percent,
                blocking=blocking,
            )

    def move_pose_increment(
        self,
        arm: str,
        delta_pose: list[float],
        *,
        velocity_percent: int,
        blocking: bool,
    ) -> None:
        delta = _numeric_values(delta_pose, 6, "pose increment")
        if not 1 <= velocity_percent <= 100:
            raise ValueError("velocity_percent must be in range 1..100")
        arm = _validate_arm(arm)
        with self._arm_locks[arm]:
            self._require_open()
            self._runtime.move_linear_step(
                arm,
                delta,
                velocity_percent=velocity_percent,
                blocking=blocking,
            )

    def emergency_stop(self) -> None:
        with self._stop_lock:
            self._require_open()
            for arm in self._arm_locks:
                self._stop_epoch[arm] += 1
            self._runtime.emergency_stop()

    def set_drag_mode(self, arm: str, *, enabled: bool) -> None:
        arm = _validate_arm(arm)
        with self._arm_locks[arm]:
            self._require_open()
            self._runtime.set_drag_mode(arm, enabled=enabled)

    def start_recording(self) -> None:
        with self._arm_locks["A"], self._arm_locks["B"]:
            self._require_open()
            if not self._runtime.collect_data():
                raise RuntimeError("Tianji recording not started; already active or rejected")

    def save_recording(self, directory: str | Path) -> None:
        with self._arm_locks["A"], self._arm_locks["B"]:
            self._require_open()
            if not self._runtime.save_recording(str(Path(directory).expanduser().resolve())):
                raise RuntimeError("Tianji recording was not saved")

    def run_trajectory(self, arm: str, path: str | Path, *, blocking: bool = True) -> int:
        target = Path(path).expanduser().resolve()
        if target.suffix.lower() != ".fmv" or not target.is_file():
            raise ValueError("Tianji playback requires an existing .fmv file")
        arm = _validate_arm(arm)
        epoch = self._stop_epoch[arm]
        with self._arm_locks[arm]:
            self._require_open()
            if epoch != self._stop_epoch[arm]:
                raise RuntimeError("停止后已取消排队的轨迹指令")
            result = self._runtime.run_trajectory(arm, str(target), blocking=blocking)
            if type(result) is not int or result not in (0, 1):
                raise RuntimeError(f"Tianji SDK returned an unknown playback result: {result!r}")
            return result

    def read_state(self, arm: str) -> dict[str, object]:
        sdk_arm = _validate_arm(arm)
        with self._arm_locks[sdk_arm]:
            return self._read_state_locked(sdk_arm)

    def try_read_state(self, arm: str) -> dict[str, object] | None:
        """Skip this sample if the arm is busy. SDK I/O still belongs on a worker."""
        sdk_arm = _validate_arm(arm)
        lock = self._arm_locks[sdk_arm]
        if not lock.acquire(blocking=False):
            return None
        try:
            return self._read_state_locked(sdk_arm)
        finally:
            lock.release()

    def _read_state_locked(self, sdk_arm: str) -> dict[str, object]:
        self._require_open()
        payload = self._runtime.read_state(sdk_arm)
        return {
            **payload,
            "pose": _numeric_values(payload.get("pose"), 6, "pose"),
            "joints": _numeric_values(payload.get("joints"), 7, "joints"),
            "error_code": _error_code(payload.get("error_code", 0)),
        }

    def close(self) -> None:
        with self._arm_locks["A"], self._arm_locks["B"], self._stop_lock:
            if self._closed:
                return
            self._runtime.close()
            self._closed = True

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("Tianji driver is closed")


class _OfficialTianjiSdkRuntime:
    """Translate the official SDK's public value objects at one boundary."""

    def __init__(
        self,
        *,
        controller_ip: str,
        subscription_interval_seconds: float,
        left_base_transform: Sequence[Sequence[float]],
        right_base_transform: Sequence[Sequence[float]],
        left_tool_transform: Sequence[Sequence[float]],
        right_tool_transform: Sequence[Sequence[float]],
        joint_limits_rad: Sequence[Sequence[float]],
        trajectory_directory: str | Path | None,
        rack_pvt_directory: str | Path | None = None,
        movej_tolerance: float = 0.01,
        movej_p_tolerance: float = 0.01,
        movel_tolerance: float = 0.02,
        movel_step_tolerance: float = 0.02,
        run_trajectory_tolerance: float = 0.01,
    ) -> None:
        self._rack_pvt_directory = Path(rack_pvt_directory) if rack_pvt_directory else None
        self._movej_tolerance = movej_tolerance
        self._movej_p_tolerance = movej_p_tolerance
        self._movel_tolerance = movel_tolerance
        self._movel_step_tolerance = movel_step_tolerance
        self._run_trajectory_tolerance = run_trajectory_tolerance
        try:
            from tj_robot_proj import (
                Arm,
                ArmConfig,
                ArmCollectionDataOption,
                JointsLimit,
                RobotClient,
                RobotConfig,
                SE3,
                SO3,
                TransformationConfig,
            )
        except ImportError as exc:
            raise RuntimeError(
                "Tianji SDK unavailable; install the platform-specific tj-robot-proj 0.2 wheel"
            ) from exc

        limits = JointsLimit.from_rad(
            tuple(tuple(pair) for pair in joint_limits_rad),
            num_joints=7,
        )
        left_config = ArmConfig(
            arm=Arm.LEFT,
            trans_config=TransformationConfig(
                T_base_ref_world=SE3.from_matrix(left_base_transform),
                T_tool_ref_end=SE3.from_matrix(left_tool_transform),
            ),
            joints_limit=limits,
        )
        right_config = ArmConfig(
            arm=Arm.RIGHT,
            trans_config=TransformationConfig(
                T_base_ref_world=SE3.from_matrix(right_base_transform),
                T_tool_ref_end=SE3.from_matrix(right_tool_transform),
            ),
            joints_limit=limits,
        )
        self._arm_type = {"A": Arm.LEFT, "B": Arm.RIGHT}
        self._bases = {"A": left_base_transform, "B": right_base_transform}
        self._joint_limits_rad = joint_limits_rad
        self._pose_factory = lambda pose: SE3(
            SO3.from_xyz_euler(pose[3], pose[4], pose[5]),
            pose[:3],
        )
        self._client = RobotClient(
            RobotConfig(
                controller_ip=controller_ip,
                left_arm_config=left_config,
                right_arm_config=right_config,
                left_arm_collection_data_option=ArmCollectionDataOption(
                    arm=Arm.LEFT,
                    data_types=tuple(range(7)),
                ),
                right_arm_collection_data_option=ArmCollectionDataOption(
                    arm=Arm.RIGHT,
                    data_types=tuple(range(7)),
                ),
                traj_data_dir=str(trajectory_directory or _default_trajectory_directory()),
                subscription_interval_seconds=subscription_interval_seconds,
            )
        )

    @property
    def diagnostic_session(self) -> object:
        return self._client._session

    def initialize(self) -> None:
        self._client.initialize()

    def confirm_standstill(self, *, teaching_arm: str | None = None) -> bool:
        from .feedback import confirm_standstill

        index = {"A": 0, "B": 1}[teaching_arm] if teaching_arm is not None else None
        return confirm_standstill(self._client._session, teaching_index=index)

    def rack_executor(self, arm: str) -> RackExecutor:
        from .rack_execution import RackExecutor
        from .rack_motion import RackPlanner, model_limits

        planner = RackPlanner(
            self._client._session.kinematics, self._bases[arm], model_limits(self._joint_limits_rad),
        )
        return RackExecutor(
            self._client, self._arm_type[arm], planner, pvt_directory=self._rack_pvt_directory,
        )

    def move_linear(
        self,
        arm: str,
        pose: Sequence[float],
        *,
        velocity_percent: int,
        blocking: bool,
        tolerance: float | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        index = {"A": 0, "B": 1}[arm]
        label = ("左臂", "右臂")[index]
        limit = self._movel_tolerance if tolerance is None else min(self._movel_tolerance, tolerance)
        target = self._pose_factory(pose)
        with MotionDiagnostics(self._client._session, arm, "MoveL") as trace:
            if blocking:
                trace.watch_movel(getattr(self, "_bases", {}).get(arm, ()), target, limit)
            # Recheck after registration, including for nonblocking requests.
            if stop_requested is not None and stop_requested():
                raise RuntimeError("停止后已取消排队的运动指令")
            try:
                result = _call_motion(
                    arm, "MoveL",
                    lambda: self._client.movel(
                        self._arm_type[arm],
                        target,
                        vel=velocity_percent,
                        is_block=blocking,
                        tolerance=limit,
                    ),
                )
            except Exception:
                if blocking:
                    logger.warning(
                        "天机%s MoveL 异常后反馈，速度 %d%%，%s",
                        label, velocity_percent, describe_feedback(self._client, index),
                    )
                raise
            if type(result) is not int or result not in (0, 1):
                raise RuntimeError(f"天机{label} MoveL 返回值无效（{result!r}）")
            if result == 1:
                raise RuntimeError(f"天机{label} MoveL 被末端按钮中断")
            if blocking:
                # SDK 0.2 returns on pose tolerance, possibly during deceleration.
                # Keep the driver's command lock until this arm has actually settled.
                trace.stage("SDK 已返回，等待停稳")
                sample = wait_for_standstill(
                    self._client._session, index, " MoveL", stop_requested=stop_requested,
                )
                logger.info("天机%s MoveL 已停稳，速度 %d%%，%s", label, velocity_percent, sample.status)

    def read_state(self, arm: str) -> dict[str, object]:
        if not self._client.connected or self._client.closed:
            raise RuntimeError("Tianji controller is disconnected")
        state = self._client.get_arm_data(self._arm_type[arm])
        translation = tuple(float(value) for value in state.T_end_ref_world.translation)
        rotation = tuple(float(value) for value in state.T_end_ref_world.rotation.xyz_euler)
        return {
            "pose": [*translation, *rotation],
            "joints": list(state.joints_pos.pos_deg),
            "joint_velocities_deg_s": list(state.joints_vel.vel_deg_s),
            "button_pressed": state.button_pressed,
            "error_code": 0,
        }

    def move_joint_pose(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        result = _call_motion(
            arm, "MoveJ_P",
            lambda: self._client.movej_p(
                self._arm_type[arm], self._pose_factory(pose),
                vel=velocity_percent, is_block=blocking,
                tolerance=self._movej_p_tolerance,
            ),
        )
        _check_joint_result(arm, result)

    def move_joints(
        self, arm: str, joints: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        result = _call_motion(
            arm, "MoveJ",
            lambda: self._client.movej(
                self._arm_type[arm],
                joints_deg=joints,
                vel=velocity_percent,
                is_block=blocking,
                tolerance=self._movej_tolerance,
            ),
        )
        _check_joint_result(arm, result)

    def move_linear_step(
        self, arm: str, pose: Sequence[float], *, velocity_percent: int, blocking: bool
    ) -> None:
        self._client.movel_step(
            self._arm_type[arm],
            self._pose_factory(pose),
            vel=velocity_percent,
            is_block=blocking,
            tolerance=self._movel_step_tolerance,
        )

    def set_drag_mode(self, arm: str, *, enabled: bool) -> None:
        if enabled:
            self._client.change_to_drag_mode(self._arm_type[arm])
        else:
            self._client.change_to_norm_mode(self._arm_type[arm])

    def quick_stop(self, arm: str) -> None:
        self._client.quick_stop(self._arm_type[arm])

    def emergency_stop(self) -> None:
        self._client.soft_emergency_stop()

    def collect_data(self) -> bool:
        return self._client.collect_data()

    def save_recording(self, directory: str) -> bool:
        return self._client.stop_and_save_data(directory)

    def run_trajectory(self, arm: str, path: str, *, blocking: bool) -> int:
        return self._client.run_trajectory(
            self._arm_type[arm],
            fmv_trajectory_path=path,
            is_block=blocking,
            tolerance=self._run_trajectory_tolerance,
        )

    def close(self) -> None:
        self._client.close()


def _log_motion_request(
    arm: str, motion: str, target: Sequence[float], velocity_percent: int, blocking: bool,
) -> None:
    """Keep synchronous log I/O before the driver's final stop-epoch check."""
    label = {"A": "左臂", "B": "右臂"}[arm]
    unit = "关节角（°）" if motion == "MoveJ" else "位姿（m/rad）"
    logger.info(
        "天机%s %s 准备调用 SDK，速度 %d%%，blocking=%s，目标%s %s",
        label, motion, velocity_percent, blocking, unit, tuple(target),
    )


def _call_motion(arm: str, motion: str, invoke: Callable[[], object]) -> object:
    """Time only the SDK call. Feedback confirmation, when required, follows separately."""
    label = {"A": "左臂", "B": "右臂"}[arm]
    started = monotonic()
    try:
        result = invoke()
    except Exception as exc:
        logger.warning(
            "天机%s %s SDK 异常，耗时 %.3f s，%s",
            label, motion, monotonic() - started, type(exc).__name__,
        )
        raise
    logger.info(
        "天机%s %s SDK 返回，结果 %r，耗时 %.3f s",
        label, motion, result, monotonic() - started,
    )
    return result


def _check_joint_result(arm: str, result: object) -> None:
    if type(result) is not int or result not in (0, 1):
        raise RuntimeError(f"天机 {arm} MoveJ 返回值无效（{result!r}）")
    if result == 1:
        raise RuntimeError(f"天机 {arm} MoveJ 被末端按钮中断")


def _validate_arm(arm: str) -> str:
    normalized = str(arm).strip().upper()
    if normalized not in {"A", "B"}:
        raise ValueError(f"Tianji arm must be A or B, got {arm!r}")
    return normalized


def _default_trajectory_directory() -> Path:
    from ....configuration.data_paths import ApplicationDataPaths
    from ....configuration.settings import DataSettings

    return ApplicationDataPaths.from_settings(
        DataSettings(),
        "tianji-tianji-dual",
    ).trajectories_directory


def _numeric_values(value: object, length: int, label: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != length:
        raise RuntimeError(f"Tianji {label} must contain {length} values")
    if any(isinstance(item, bool) for item in value):
        raise RuntimeError(f"Tianji {label} must not contain boolean values")
    try:
        result = [float(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Tianji {label} must be numeric") from exc
    if not all(math.isfinite(item) for item in result):
        raise RuntimeError(f"Tianji {label} contains non-finite values")
    return result


def _error_code(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise RuntimeError("Tianji error_code must be numeric")
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError("Tianji error_code must be numeric") from exc
