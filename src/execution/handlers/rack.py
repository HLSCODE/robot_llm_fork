"""Run-scoped, ordered rack operations; an unfinished reservation survives interruption."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import ExitStack
import sqlite3

from ...devices import ArmId, ArmMotion, CartesianPose, DeviceRuntime, MotionMode, MotionOptions
from ...devices.runtime.ids import ROBOT_SYSTEM
from ...domain.action_schema import arm_speed_override
from ...domain.tube_rack import FourCornerRackGeometry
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

    def end_run(self) -> None:
        self.current = None
        self._lease.close()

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
                geometry = self.racks.geometry(name)
                self._lease.enter_context(self.racks.inventory_lease())
                index, token = self.racks.reserve(
                    name,
                    geometry,
                    placing,
                    requested_index=requested_index,
                )
                self.current = Reservation(name, geometry, placing, index, token)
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
                    self.end_run()
                else:
                    pose = selected.geometry.pose(selected.index, above=stage != "下探")
                    robot = self.runtime.require(ROBOT_SYSTEM, ArmMotion)
                    arm = ArmId.parse(selected.geometry.arm)
                    target = CartesianPose.from_iterable(pose)
                    options = self.motion.with_velocity_override(arm_speed_override(parameters))
                    context.invoke(
                        "rack.move_to_pose",
                        lambda: robot.move_to_pose(arm, target, MotionMode.LINEAR, options),
                    )
                    selected.next_stage = {"到孔上方": "下探", "下探": "抬升", "抬升": "完成"}[
                        stage
                    ]
        except (ActionCancelledError, ActionTimeoutError):
            raise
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
