"""Stage-wise centrifuge transfers built from taught robot points.

The centrifuge itself is not treated as a robot motion target.  This handler
only coordinates the vendor-independent robot and gripper capabilities.  A
workflow can therefore pause, stop, or resume between every safety-critical
stage, while the actual taught poses stay in profile-local configuration.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import json
import logging
import math
from pathlib import Path
import tomllib

from ...devices import (
    ArmId,
    ArmMotion,
    CartesianPose,
    DeviceRuntime,
    GripperControl,
    MotionMode,
    MotionOptions,
)
from ...devices.runtime.ids import ROBOT_SYSTEM
from ...devices.end_effectors import end_effectors
from ...devices.end_effectors.providers import Gripper
from ...domain.action_schema import arm_speed_override
from ...domain.models import ActionDefinition, ActionType
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)


logger = logging.getLogger(__name__)


CENTRIFUGE_ROUTES: dict[str, tuple[str, ...]] = {
    # The source/destination operation is deliberately outside this handler.
    # The placement route starts with a tube already held by the gripper.
    "centrifuge_place": (
        "centrifuge_via",
        "centrifuge_front",
        "centrifuge_bottom",
        "release",
        "centrifuge_front_exit",
        "centrifuge_via_exit",
    ),
    # The pick route leaves the centrifuge with a tube held by the gripper;
    # the caller is responsible for the next destination.
    "centrifuge_pick": (
        "open",
        "centrifuge_via",
        "centrifuge_lift",
        "centrifuge_pick",
        "grip",
        "centrifuge_lift_exit",
        "centrifuge_via_exit",
    ),
}
_POINT_STAGES = {
    "centrifuge_via",
    "centrifuge_front",
    "centrifuge_bottom",
    "centrifuge_front_exit",
    "centrifuge_via_exit",
    "centrifuge_lift",
    "centrifuge_pick",
    "centrifuge_lift_exit",
}


@dataclass(frozen=True, slots=True)
class CentrifugePoints:
    """Named Cartesian poses used by the two supported transfer routes."""

    poses: Mapping[str, tuple[float, ...]]
    modes: Mapping[str, MotionMode] | None = None

    def __post_init__(self) -> None:
        normalized: dict[str, tuple[float, ...]] = {}
        for name, value in self.poses.items():
            key = str(name).strip()
            if not key:
                raise ValueError("centrifuge point name must not be empty")
            pose = _parse_pose(value, key)
            normalized[key] = pose
        object.__setattr__(self, "poses", normalized)
        source_modes = self.modes or {}
        normalized_modes = {
            str(name): mode if isinstance(mode, MotionMode) else MotionMode.parse(mode)
            for name, mode in source_modes.items()
        }
        unknown_modes = set(normalized_modes) - set(normalized)
        if unknown_modes:
            raise ValueError("离心机运动模式引用了未知点位: " + ", ".join(sorted(unknown_modes)))
        object.__setattr__(self, "modes", normalized_modes)

    def pose(self, name: str) -> tuple[float, ...]:
        try:
            return self.poses[name]
        except KeyError as exc:
            raise ValueError(f"缺少离心机示教点: {name}") from exc

    def mode(self, name: str) -> MotionMode:
        return (self.modes or {}).get(name, MotionMode.LINEAR)

    @classmethod
    def from_actions(
        cls,
        actions: Sequence[ActionDefinition | object],
        mapping: Mapping[str, str],
        *,
        arm: str,
    ) -> "CentrifugePoints":
        expected_arm = {"left": "左", "right": "右"}.get(arm, arm)
        by_name: dict[str, ActionDefinition | object] = {}
        for action in actions:
            name = getattr(action, "name", None)
            if isinstance(name, str) and name.strip():
                normalized_name = name.strip()
                if normalized_name in by_name:
                    raise ValueError(f"离心机示教动作名称不唯一: {normalized_name}")
                by_name[normalized_name] = action

        poses: dict[str, tuple[float, ...]] = {}
        modes: dict[str, MotionMode] = {}
        for key, action_name in mapping.items():
            if not isinstance(action_name, str) or not action_name.strip():
                raise ValueError(f"离心机点位 {key} 必须配置动作名称")
            action = by_name.get(action_name.strip())
            if action is None:
                raise ValueError(f"缺少离心机示教动作: {action_name}")
            if getattr(action, "type", None) is not ActionType.MOVE:
                raise ValueError(f"离心机示教动作 {action_name} 必须是移动类动作")
            parameters = getattr(action, "parameters", {})
            if not isinstance(parameters, Mapping):
                raise ValueError(f"离心机示教动作 {action_name} 参数无效")
            if parameters.get("目标", "机械臂") != "机械臂":
                raise ValueError(f"离心机示教动作 {action_name} 必须是机械臂绝对点位")
            if parameters.get("臂") != expected_arm:
                raise ValueError(f"离心机示教动作 {action_name} 必须属于{expected_arm}臂")
            if parameters.get("模式") not in {"move_j", "move_l"}:
                raise ValueError(f"离心机示教动作 {action_name} 必须指定 move_j 或 move_l")
            if (parameters.get("补偿") or {}).get("mode", "none") != "none":
                raise ValueError(f"离心机示教动作 {action_name} 不支持补偿点位")
            poses[str(key)] = _parse_pose(parameters.get("点位"), action_name)
            modes[str(key)] = MotionMode.parse(parameters["模式"])
        return cls(poses, modes)

    @classmethod
    def from_file(
        cls,
        path: Path,
        actions: Sequence[ActionDefinition | object],
        *,
        arm: str,
    ) -> "CentrifugePoints":
        if not path.is_file():
            return cls({})
        with path.open("rb") as stream:
            document = tomllib.load(stream)
        arm_document = document.get(arm)
        if isinstance(arm_document, dict) and "points" in arm_document:
            points = arm_document.get("points", {})
        else:
            points = document.get("points", {})
        if not isinstance(points, dict):
            raise ValueError(f"{path} 的 [points] 必须是 TOML 表")
        if any(not isinstance(value, str) or not value.strip() for value in points.values()):
            raise ValueError(f"{path} 的 [points] 值必须是非空动作名称")
        mapping = {str(key): value for key, value in points.items()}
        return cls.from_actions(actions, mapping, arm=arm)


CentrifugePointSource = (
    CentrifugePoints | Mapping[str, CentrifugePoints] | Callable[[str], CentrifugePoints]
)


@dataclass(frozen=True, slots=True)
class _TransferState:
    route: str
    arm: ArmId
    next_stage: str
    points: CentrifugePoints


class CentrifugeHandler:
    """Execute one explicit stage of a centrifuge transfer route."""

    _OPERATION = "centrifuge.transfer"

    def __init__(
        self,
        runtime: DeviceRuntime,
        points: CentrifugePointSource,
        *,
        velocity_percent: int = 10,
    ) -> None:
        if not 1 <= velocity_percent <= 100:
            raise ValueError("centrifuge velocity_percent must be between 1 and 100")
        self._runtime = runtime
        self._points = points
        self._velocity_percent = velocity_percent
        self.current: _TransferState | None = None

    def branch(self) -> CentrifugeHandler:
        return CentrifugeHandler(self._runtime, self._points, velocity_percent=self._velocity_percent)

    def end_run(self) -> None:
        self.current = None

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            route = _required_text(parameters, "route")
            stage = _required_text(parameters, "stage")
            arm = ArmId.parse(_required_text(parameters, "arm"))
            stages = CENTRIFUGE_ROUTES.get(route)
            if stages is None:
                raise ValueError(f"未知离心机流程: {route}")
            if stage not in stages:
                raise ValueError(f"流程 {route} 不支持阶段: {stage}")
            if self.current is None:
                if stage != stages[0]:
                    raise ValueError(f"离心机流程必须从 {stages[0]} 开始")
                # Resolve once before the first device command. Edits during a
                # transfer must not change its remaining approach or exit path.
                points = self._points_for_arm(arm)
                for name in stages:
                    if name in _POINT_STAGES:
                        points.pose(name)
                self.current = _TransferState(route, arm, stage, points)
            elif (
                self.current.route != route
                or self.current.arm is not arm
                or self.current.next_stage != stage
            ):
                raise ValueError(
                    f"离心机阶段顺序错误，下一阶段应为 {self.current.next_stage}"
                )

            self._execute_stage(self.current, parameters, context)
            index = stages.index(stage)
            if index == len(stages) - 1:
                self.current = None
            else:
                self.current = replace(self.current, next_stage=stages[index + 1])
            return context.success(operation=self._OPERATION, device_id=ROBOT_SYSTEM)
        except (ActionCancelledError, ActionTimeoutError):
            raise
        except ValueError as exc:
            return context.failure(
                ActionResultCode.OPERATION_REJECTED,
                str(exc),
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )
        except Exception as exc:
            if self.current is not None:
                logger.warning(
                    "离心机阶段执行失败 action=%r arm=%s route=%s stage=%s",
                    context.action_name,
                    self.current.arm.value,
                    self.current.route,
                    self.current.next_stage,
                )
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                f"离心机流程执行失败: {exc}",
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                error=exc,
            )

    def _execute_stage(
        self,
        state: _TransferState,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> None:
        arm, stage = state.arm, state.next_stage
        if stage in {"open", "release", "grip"}:
            gripper = self._resolve_gripper(arm, parameters)
            if stage in {"open", "release"}:
                operation = gripper.open
            else:
                operation = gripper.grip
            context.invoke(f"{self._OPERATION}.{stage}", operation)
            return

        pose = CartesianPose.from_iterable(state.points.pose(stage))
        motion = self._runtime.require(ROBOT_SYSTEM, ArmMotion)
        speed = arm_speed_override(parameters)
        options = MotionOptions(
            velocity_percent=self._velocity_percent if speed is None else speed,
            blocking=True,
            connected=False,
            blend_radius=0,
        )
        context.invoke(
            f"{self._OPERATION}.{stage}",
            lambda: motion.move_to_pose(arm, pose, state.points.mode(stage), options),
        )

    def _resolve_gripper(self, arm: ArmId, parameters: ActionParameters) -> Gripper:
        """Prefer the configured end-effector provider, with robot fallback.

        The fallback keeps direct RealMan integrated gripper adapters usable,
        while Tianji and exchangeable tools go through the same provider
        routing as regular gripper actions.
        """
        routing = end_effectors(self._runtime)
        tool_id = str(parameters.get("tool_id") or "").strip()
        if routing.settings.configured:
            target = routing.resolve("gripper", arm=arm, tool_id=tool_id)
            return routing.gripper(target)
        integrated = self._runtime.require(ROBOT_SYSTEM, GripperControl)

        class _IntegratedGripper:
            def open(self) -> None:
                integrated.open_gripper(arm)

            def grip(self) -> None:
                integrated.close_gripper(arm)

        return _IntegratedGripper()

    def _points_for_arm(self, arm: ArmId) -> CentrifugePoints:
        if callable(self._points):
            return self._points(arm.value)
        if isinstance(self._points, CentrifugePoints):
            return self._points
        points = self._points.get(arm.value)
        if points is None:
            raise ValueError(f"未配置{arm.value}臂的离心机点位")
        return points


def _required_text(parameters: ActionParameters, name: str) -> str:
    value = str(parameters.get(name, "")).strip()
    if not value:
        raise ValueError(f"离心机动作缺少参数: {name}")
    return value


def _parse_pose(value: object, name: str) -> tuple[float, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} 点位不是有效 JSON") from exc
    if not isinstance(value, (list, tuple)) or len(value) != 6:
        raise ValueError(f"{name} 必须包含六个笛卡尔位姿分量")
    pose = tuple(float(item) for item in value)
    if not all(math.isfinite(item) for item in pose):
        raise ValueError(f"{name} 点位必须是有限数值")
    return pose


__all__ = ["CentrifugeHandler", "CentrifugePoints", "CentrifugePointSource"]
