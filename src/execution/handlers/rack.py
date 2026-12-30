"""Run-scoped, ordered rack operations; an unfinished reservation survives interruption."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from contextlib import ExitStack
import sqlite3

from ...devices import (
    ArmId, ArmMotion, CartesianPose, DeviceCapability, DeviceRuntime, MotionMode, MotionOptions,
)
from ...devices.runtime.arm_models import ArmFeedbackTimeout
from ...devices.runtime.contracts import PreparedRackMotion, RackCalibration, RackMotion
from ...devices.runtime.ids import ROBOT_SYSTEM
from ...domain.action_schema import arm_speed_override
from ...domain.tube_rack import FourCornerRackGeometry, RackJointCalibration
from ...persistence.tube_racks import TubeRacks
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)


@dataclass
class Reservation:
    name: str
    geometry: FourCornerRackGeometry
    placing: bool
    index: int
    token: str
    calibration: RackJointCalibration | None = None
    rack_robot: RackMotion | None = None
    motion: PreparedRackMotion | None = None
    next_stage: str = "到孔上方"


class RackHandler:
    def __init__(self, runtime: DeviceRuntime, racks: TubeRacks | None, velocity: int) -> None:
        self.runtime = runtime
        self.motion = MotionOptions(
            velocity_percent=velocity, blocking=True, connected=False, blend_radius=0
        )
        self.racks = racks
        self.current: Reservation | None = None
        self._lease = ExitStack()
        self._plan_arms: Mapping[str, str] | None = None
        self._plan_lease = ExitStack()

    def begin_parallel_run(self, arms: Mapping[str, str]) -> None:
        if not self.racks:
            raise ValueError("缺少试管架配置")
        self._plan_lease.enter_context(self.racks.transfer_lease(frozenset(arms)))
        self._plan_arms = arms

    def branch(self) -> RackHandler:
        child = RackHandler(self.runtime, self.racks, self.motion.velocity_percent)
        child._plan_arms = self._plan_arms
        return child

    def end_run(self) -> None:
        self.current = None
        self._lease.close()
        self._plan_lease.close()
        self._plan_arms = None

    def __call__(
        self, parameters: ActionParameters, context: ActionExecutionContext
    ) -> ActionHandlerResult:
        name = parameters.get("rack")
        direction = parameters.get("direction")
        stage = parameters.get("stage")
        requested_index = parameters.get("hole")
        try:
            if (
                not self.racks
                or not isinstance(name, str)
                or not name
                or direction not in {"放管", "取管"}
            ):
                raise ValueError("缺少试管架配置或取放方向")
            placing = direction == "放管"
            if stage == "预留":
                if self.current is not None:
                    raise ValueError("上一个孔位尚未完成")
                geometry, calibration = self.racks.station(name)
                if self._plan_arms is not None and self._plan_arms.get(name) != geometry.arm:
                    raise ValueError(f"试管架 {name} 机械臂绑定已变更，请重新执行预检")
                if not self.racks.simulation:
                    # A reservation must not initialize the controller or change servo mode.
                    capabilities = self.runtime.snapshot(ROBOT_SYSTEM).capabilities
                    supports_rack = DeviceCapability.RACK_MOTION in capabilities
                    if supports_rack and calibration is None:
                        raise ValueError(f"试管架 {name} 缺少 keep_ja 七轴示教配置，拒绝普通直线运动")
                    if not supports_rack and calibration is not None:
                        raise ValueError("当前机械臂不支持试管架七轴轨迹预检")
                    if supports_rack:
                        ready = self.runtime.get_if_ready(ROBOT_SYSTEM)
                        if ready is not None:
                            if not isinstance(ready, RackMotion):
                                raise ValueError("当前机械臂不支持试管架反馈检查")
                            context.invoke(
                                "rack.feedback",
                                lambda: ready.check_rack_feedback(ArmId.parse(geometry.arm)),
                            )
                            if calibration is not None and isinstance(ready, RackCalibration):
                                ready.check_rack_calibration(geometry, calibration)
                if self._plan_arms is None:
                    self._lease.enter_context(self.racks.inventory_lease())
                index, token = self.racks.reserve(
                    name,
                    geometry,
                    placing,
                    requested_index=requested_index,
                )
                self.current = Reservation(name, geometry, placing, index, token, calibration)
                context.log(f"{name} {direction}：预留第 {index + 1} 孔", "info")
            else:
                selected = self.current
                if (
                    selected is None
                    or selected.name != name
                    or selected.placing != placing
                    or selected.next_stage != stage
                    or (
                        requested_index is not None
                        and requested_index != selected.index + 1
                    )
                ):
                    raise ValueError("孔位步骤不匹配：请从预留开始，依次接近、下探、抬升、完成")
                if stage == "完成":
                    self.racks.finish(name, selected.index, selected.token, placing)
                    self.current = None
                    self._lease.close()
                else:
                    robot = self.runtime.require(ROBOT_SYSTEM, ArmMotion)
                    override = arm_speed_override(parameters)
                    options = self.motion.with_velocity_override(override)
                    calibration = selected.calibration
                    if calibration is not None and not self.racks.simulation:
                        if not isinstance(robot, RackMotion) or (
                            selected.rack_robot is not None and robot is not selected.rack_robot
                        ):
                            raise ValueError("机械臂已变更，无法执行已预检的轨迹")
                        if self.racks.station(name) != (selected.geometry, calibration):
                            raise ValueError("预留后试管架标定已变更，停止执行并保留预留")

                        def stop_requested() -> bool:
                            return context.stop_requested

                        if stage == "到孔上方":
                            selected.rack_robot = robot
                            selected.motion = context.invoke(
                                "rack.prepare",
                                lambda: robot.prepare_rack_motion(
                                    selected.geometry, calibration, selected.index,
                                    options.velocity_percent, picking=not selected.placing,
                                    stop_requested=stop_requested,
                                ),
                            )
                            speed = min(options.velocity_percent, calibration.max_velocity_percent)
                            context.log(
                                f"{name} 第 {selected.index + 1} 孔接近、下探、抬升预检通过，速度 {speed}%",
                                "info",
                            )
                        if selected.motion is None:
                            raise ValueError("缺少已预检的试管架轨迹")
                        run = selected.motion
                        context.invoke(
                            "rack.keep_ja",
                            lambda: run(stage, override, context.checkpoint, stop_requested),
                        )
                    else:
                        if isinstance(robot, RackMotion):
                            raise ValueError("七轴试管架未完成标定，拒绝普通直线运动")
                        if stage == "抬升" and not selected.placing:
                            pose = selected.geometry.pick_lift_pose(selected.index)
                        else:
                            pose = selected.geometry.pose(selected.index, above=stage != "下探")
                        arm = ArmId.parse(selected.geometry.arm)
                        target = CartesianPose.from_iterable(pose)
                        context.invoke(
                            "rack.move_to_pose",
                            lambda: robot.move_to_pose(arm, target, MotionMode.LINEAR, options),
                        )
                    selected.next_stage = {"到孔上方": "下探", "下探": "抬升", "抬升": "完成"}[
                        stage
                    ]
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except ArmFeedbackTimeout as exc:
            return context.failure(
                ActionResultCode.DEVICE_UNAVAILABLE,
                str(exc),
                operation="rack.feedback",
                device_id=ROBOT_SYSTEM,
                error=exc,
            )
        except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
            return context.failure(
                ActionResultCode.OPERATION_REJECTED, str(exc), operation="rack.step"
            )
        except Exception as exc:
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                str(exc),
                operation="rack.step",
                device_id=ROBOT_SYSTEM,
                error=exc,
            )
        return context.success(operation="rack.step")
