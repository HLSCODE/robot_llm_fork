"""Explicit two-point shaker transfers.

The shaker is intentionally modelled as a taught-point station rather than a
geometric array.  Every hole owns two independent Cartesian poses: one for
insertion/placement and one for picking.  This keeps the handler usable for
irregular circular fixtures whose radius and pitch are not known in advance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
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
from ...devices.end_effectors import end_effectors
from ...devices.end_effectors.providers import Gripper
from ...devices.runtime.ids import ROBOT_SYSTEM
from ...domain.action_schema import arm_speed_override
from ...domain.holes import normalize_coordinate
from ...domain.models import ActionDefinition, ActionType
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)


_ROUTES: dict[str, tuple[str, ...]] = {
    "place": ("safe_in", "place", "release", "safe_out"),
    "pick": ("open", "safe_in", "pick", "grip", "lift", "safe_out"),
}


@dataclass(frozen=True, slots=True)
class ShakerHole:
    """The two taught poses belonging to one shaker hole."""

    place_pose: tuple[float, ...]
    pick_pose: tuple[float, ...]
    place_mode: MotionMode = MotionMode.LINEAR
    pick_mode: MotionMode = MotionMode.LINEAR
    coordinate: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "place_pose", _parse_pose(self.place_pose, "place_pose"))
        object.__setattr__(self, "pick_pose", _parse_pose(self.pick_pose, "pick_pose"))
        object.__setattr__(self, "place_mode", _parse_motion_mode(self.place_mode))
        object.__setattr__(self, "pick_mode", _parse_motion_mode(self.pick_mode))
        if self.coordinate != "":
            object.__setattr__(self, "coordinate", normalize_coordinate(self.coordinate))


@dataclass(frozen=True, slots=True)
class ShakerStation:
    """A named shaker station with a shared safe pose and fixed lift distance."""

    station_id: str
    arm: ArmId
    safe_pose: tuple[float, ...]
    holes: Mapping[str, ShakerHole]
    lift_distance_mm: float = 20.0
    label: str = ""

    def __post_init__(self) -> None:
        station_id = str(self.station_id).strip()
        if not station_id:
            raise ValueError("shaker station_id must not be empty")
        object.__setattr__(self, "station_id", station_id)
        object.__setattr__(self, "arm", _parse_arm(self.arm))
        object.__setattr__(self, "safe_pose", _parse_pose(self.safe_pose, "safe_pose"))
        try:
            lift = float(self.lift_distance_mm)
        except (TypeError, ValueError) as exc:
            raise ValueError("shaker lift_distance_mm must be numeric") from exc
        if not math.isfinite(lift) or lift <= 0 or lift > 500:
            raise ValueError("shaker lift_distance_mm must be between 0 and 500")
        object.__setattr__(self, "lift_distance_mm", lift)
        normalized: dict[str, ShakerHole] = {}
        for hole_id, hole in self.holes.items():
            key = str(hole_id).strip()
            if not key:
                raise ValueError("shaker hole_id must not be empty")
            if not isinstance(hole, ShakerHole):
                raise TypeError(f"shaker hole {key} must be a ShakerHole")
            normalized[key] = hole
        if not normalized:
            raise ValueError(f"shaker station {station_id} must define at least one hole")
        object.__setattr__(self, "holes", normalized)
        object.__setattr__(self, "label", str(self.label).strip())

    def hole_at(self, coordinate: str) -> str:
        """Resolve a taught hole by label only. Never infer geometry from its order."""
        coordinate = normalize_coordinate(coordinate)
        matches = []
        for key, hole in self.holes.items():
            label = hole.coordinate or key
            if not hole.coordinate and key.startswith("hole_"):
                label = "A" + key.removeprefix("hole_")
            if label.isascii() and label.upper() == coordinate:
                matches.append(key)
        if len(matches) != 1:
            raise ValueError(f"振荡仪 {self.station_id} 孔位 {coordinate} 未示教或存在重复映射")
        return matches[0]

    def hole(self, hole_id: str) -> ShakerHole:
        try:
            return self.holes[hole_id]
        except KeyError as exc:
            raise ValueError(
                f"shaker station {self.station_id!r} has no taught hole {hole_id!r}"
            ) from exc

    def lift_pose(self, hole_id: str) -> tuple[float, ...]:
        pose = list(self.hole(hole_id).pick_pose)
        pose[2] += self.lift_distance_mm / 1000.0
        return tuple(pose)


def load_shaker_stations(
    path: Path,
    actions: Sequence[ActionDefinition | object],
) -> dict[str, ShakerStation]:
    """Load station definitions from a profile-local TOML file.

    The file stores references to already taught MOVE actions, not duplicate
    coordinates.  A missing file returns an empty mapping so optional shaker
    hardware never blocks application startup.
    """

    if not path.is_file():
        return {}
    with path.open("rb") as stream:
        document = tomllib.load(stream)
    stations = document.get("stations", {})
    if not isinstance(stations, dict):
        raise ValueError(f"{path} [stations] must be a TOML table")
    result: dict[str, ShakerStation] = {}
    for station_id, raw in stations.items():
        if not isinstance(raw, dict):
            raise ValueError(f"{path} station {station_id!r} must be a TOML table")
        result[str(station_id)] = _station_from_document(
            str(station_id), raw, actions
        )
    return result


def _station_from_document(
    station_id: str,
    document: Mapping[str, object],
    actions: Sequence[ActionDefinition | object],
) -> ShakerStation:
    arm = _parse_arm(document.get("arm", "left"))
    by_name = _actions_by_name(actions)
    safe_action = _config_required_text(document, "safe_action")
    safe_pose, _safe_mode = _pose_from_action(by_name, safe_action, arm)
    raw_holes = document.get("holes", {})
    if not isinstance(raw_holes, dict):
        raise ValueError(f"shaker station {station_id} holes must be a TOML table")
    holes: dict[str, ShakerHole] = {}
    for hole_id, raw_hole in raw_holes.items():
        if not isinstance(raw_hole, dict):
            raise ValueError(f"shaker hole {hole_id!r} must be a TOML table")
        place_name = _config_required_text(raw_hole, "place_action")
        pick_name = _config_required_text(raw_hole, "pick_action")
        place_pose, place_mode = _pose_from_action(by_name, place_name, arm)
        pick_pose, pick_mode = _pose_from_action(by_name, pick_name, arm)
        holes[str(hole_id)] = ShakerHole(
            place_pose=place_pose,
            pick_pose=pick_pose,
            place_mode=place_mode,
            pick_mode=pick_mode,
            coordinate=raw_hole.get("coordinate", ""),
        )
    lift = document.get("lift_distance_mm", 20.0)
    if not isinstance(lift, (int, float, str)) or isinstance(lift, bool):
        raise ValueError("shaker lift_distance_mm must be numeric")
    return ShakerStation(
        station_id=station_id,
        label=str(document.get("label", "")),
        arm=arm,
        safe_pose=safe_pose,
        holes=holes,
        lift_distance_mm=float(lift),
    )


def _actions_by_name(
    actions: Sequence[ActionDefinition | object],
) -> dict[str, ActionDefinition | object]:
    by_name: dict[str, ActionDefinition | object] = {}
    for action in actions:
        name = getattr(action, "name", None)
        if isinstance(name, str) and name.strip():
            key = name.strip()
            if key in by_name:
                raise ValueError(f"duplicate taught action name: {key}")
            by_name[key] = action
    return by_name


def _pose_from_action(
    actions: Mapping[str, ActionDefinition | object],
    name: str,
    arm: ArmId,
) -> tuple[tuple[float, ...], MotionMode]:
    action = actions.get(name)
    if action is None:
        raise ValueError(f"missing taught shaker action: {name}")
    if getattr(action, "type", None) is not ActionType.MOVE:
        raise ValueError(f"shaker taught action {name} must be a MOVE action")
    parameters = getattr(action, "parameters", {})
    if not isinstance(parameters, Mapping):
        raise ValueError(f"shaker taught action {name} has invalid parameters")
    if parameters.get("目标", "机械臂") != "机械臂":
        raise ValueError(f"shaker taught action {name} must target the robot arm")
    declared_arm = parameters.get("臂")
    if declared_arm is not None and _parse_arm(declared_arm) is not arm:
        raise ValueError(f"shaker taught action {name} belongs to another arm")
    compensation = parameters.get("补偿")
    if isinstance(compensation, Mapping) and compensation.get("mode", "none") != "none":
        raise ValueError(f"shaker taught action {name} cannot use a runtime compensation")
    mode = _parse_motion_mode(parameters.get("模式", "move_l"))
    return _parse_pose(parameters.get("点位"), name), mode


@dataclass(frozen=True, slots=True)
class _TransferState:
    operation: str
    station_id: str
    hole_id: str
    arm: ArmId
    next_stage: str


class ShakerHandler:
    """Execute one explicit stage of a shaker pick/place route."""

    _OPERATION = "shaker.transfer"

    def __init__(
        self,
        runtime: DeviceRuntime,
        stations: Mapping[str, ShakerStation] | ShakerStation,
        *,
        velocity_percent: int = 10,
    ) -> None:
        if not 1 <= velocity_percent <= 100:
            raise ValueError("shaker velocity_percent must be between 1 and 100")
        self._runtime = runtime
        if isinstance(stations, ShakerStation):
            stations = {stations.station_id: stations}
        self._stations = dict(stations)
        self._velocity_percent = velocity_percent
        self.current: _TransferState | None = None

    def end_run(self) -> None:
        self.current = None

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            operation = _required_text(parameters, "operation").lower()
            stage = _required_text(parameters, "stage")
            station_id = _required_text(parameters, "station_id")
            hole_id = _required_text(parameters, "hole_id")
            arm = _parse_arm(_required_text(parameters, "arm"))
            stages = _ROUTES.get(operation)
            if stages is None:
                raise ValueError(f"unknown shaker operation: {operation}")
            if stage not in stages:
                raise ValueError(f"operation {operation} does not support stage {stage}")
            station = self._stations.get(station_id)
            if station is None:
                raise ValueError(f"shaker station is not configured: {station_id}")
            if station.arm is not arm:
                raise ValueError(
                    f"shaker station {station_id} is configured for {station.arm.value}, "
                    f"not {arm.value}"
                )
            station.hole(hole_id)
            if self.current is None:
                if stage != stages[0]:
                    raise ValueError(f"shaker {operation} must start with {stages[0]}")
                self.current = _TransferState(operation, station_id, hole_id, arm, stage)
            elif (
                self.current.operation != operation
                or self.current.station_id != station_id
                or self.current.hole_id != hole_id
                or self.current.arm is not arm
                or self.current.next_stage != stage
            ):
                raise ValueError(
                    "shaker stage order error; "
                    f"next stage should be {self.current.next_stage}"
                )

            self._execute_stage(station, hole_id, arm, stage, parameters, context)
            index = stages.index(stage)
            if index == len(stages) - 1:
                self.current = None
            else:
                self.current = _TransferState(
                    operation, station_id, hole_id, arm, stages[index + 1]
                )
            return context.success(
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                outputs={
                    "operation": operation,
                    "station_id": station_id,
                    "hole_id": hole_id,
                    "stage": stage,
                },
            )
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
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                f"shaker transfer failed: {exc}",
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                error=exc,
            )

    def _execute_stage(
        self,
        station: ShakerStation,
        hole_id: str,
        arm: ArmId,
        stage: str,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> None:
        if stage in {"open", "release", "grip"}:
            gripper = self._resolve_gripper(arm, parameters)
            operation = gripper.open if stage in {"open", "release"} else gripper.grip
            context.invoke(f"{self._OPERATION}.{stage}", operation)
            return
        hole = station.hole(hole_id)
        if stage in {"safe_in", "safe_out"}:
            pose = station.safe_pose
            mode = MotionMode.LINEAR
        elif stage == "place":
            pose = hole.place_pose
            mode = hole.place_mode
        elif stage == "pick":
            pose = hole.pick_pose
            mode = hole.pick_mode
        elif stage == "lift":
            pose = station.lift_pose(hole_id)
            mode = hole.pick_mode
        else:
            raise ValueError(f"unsupported shaker stage: {stage}")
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
            lambda: motion.move_to_pose(
                arm, CartesianPose.from_iterable(pose), mode, options
            ),
        )

    def _resolve_gripper(self, arm: ArmId, parameters: ActionParameters) -> Gripper:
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


def _required_text(parameters: Mapping[str, object], name: str) -> str:
    value = str(parameters.get(name, "")).strip()
    if not value:
        raise ValueError(f"shaker action is missing required parameter: {name}")
    return value


def _parse_pose(value: object, name: str) -> tuple[float, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must be valid JSON") from exc
    if not isinstance(value, (list, tuple)) or len(value) != 6:
        raise ValueError(f"{name} must contain six Cartesian pose values")
    pose = tuple(float(item) for item in value)
    if not all(math.isfinite(item) for item in pose):
        raise ValueError(f"{name} must contain finite numbers")
    return pose


def _config_required_text(document: Mapping[str, object], name: str) -> str:
    value = str(document.get(name, "")).strip()
    if not value:
        raise ValueError(f"shaker configuration is missing {name}")
    return value


def _parse_motion_mode(value: object) -> MotionMode:
    if isinstance(value, MotionMode):
        return value
    return MotionMode.parse(value)


def _parse_arm(value: object) -> ArmId:
    if isinstance(value, ArmId):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"左臂", "左手"}:
        return ArmId.LEFT
    if normalized in {"右臂", "右手"}:
        return ArmId.RIGHT
    return ArmId.parse(value)


__all__ = [
    "ShakerHandler",
    "ShakerHole",
    "ShakerStation",
    "load_shaker_stations",
]
