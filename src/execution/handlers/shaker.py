"""Explicit two-point shaker transfers.

The shaker is intentionally modelled as a taught-point station rather than a
geometric array.  Every hole owns two independent Cartesian poses: one for
insertion/placement and one for picking.  This keeps the handler usable for
irregular circular fixtures whose radius and pitch are not known in advance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import sqlite3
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
from ...domain.execution_plan import ExecutionPlan, iter_execution_steps
from ...domain.hole_inventory import ShakerLayout, ShakerSlot
from ...domain.holes import (
    AUTO_SHAKER_HOLE,
    REMOTE_SHAKER_HOLE,
    normalize_coordinate,
)
from ...domain.models import ActionDefinition, ActionType
from ...persistence.hole_inventory import ShakerInventory
from ..shaker_transfers import (
    ShakerStep,
    check_shaker_plan,
    require_shaker_stock,
    shaker_arm,
    stock_for_transfer,
)
from ..handler_api import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionHandlerResult,
    ActionParameters,
    ActionResultCode,
    ActionTimeoutError,
)

_DEFAULT_APPROACH_HEIGHT_MM = 50.0
_DEFAULT_LIFT_DISTANCE_MM = 20.0


def _raised_pose(pose: tuple[float, ...], distance_mm: float) -> tuple[float, ...]:
    """Offset along base Z without changing the taught XY or tool orientation."""
    return (*pose[:2], pose[2] + distance_mm / 1000.0, *pose[3:])


@dataclass(frozen=True, slots=True)
class ShakerHole:
    """The two taught poses belonging to one shaker hole."""

    place_pose: tuple[float, ...]
    pick_pose: tuple[float, ...]
    place_mode: MotionMode = MotionMode.LINEAR
    pick_mode: MotionMode = MotionMode.LINEAR
    coordinate: str = ""
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "place_pose", _parse_pose(self.place_pose, "place_pose"))
        object.__setattr__(self, "pick_pose", _parse_pose(self.pick_pose, "pick_pose"))
        object.__setattr__(self, "place_mode", _parse_motion_mode(self.place_mode))
        object.__setattr__(self, "pick_mode", _parse_motion_mode(self.pick_mode))
        if self.coordinate != "":
            object.__setattr__(self, "coordinate", normalize_coordinate(self.coordinate))

    def coordinate_for(self, hole_id: str) -> str:
        """Return the same A1 label for the editor and remote task binding."""
        if self.coordinate:
            return self.coordinate
        if hole_id.startswith("hole_"):
            hole_id = "A" + hole_id.removeprefix("hole_")
        try:
            return normalize_coordinate(hole_id)
        except ValueError:
            # Arbitrarily named holes without a coordinate are local-only.
            return ""


@dataclass(frozen=True, slots=True)
class ShakerStation:
    """A shared transit pose, with local vertical approaches at each taught hole."""

    station_id: str
    arm: ArmId
    safe_pose: tuple[float, ...]
    holes: Mapping[str, ShakerHole]
    lift_distance_mm: float = _DEFAULT_LIFT_DISTANCE_MM
    label: str = ""
    approach_height_mm: float = _DEFAULT_APPROACH_HEIGHT_MM

    def __post_init__(self) -> None:
        station_id = str(self.station_id).strip()
        if not station_id:
            raise ValueError("shaker station_id must not be empty")
        object.__setattr__(self, "station_id", station_id)
        object.__setattr__(self, "arm", shaker_arm(self.arm))
        object.__setattr__(self, "safe_pose", _parse_pose(self.safe_pose, "safe_pose"))
        for name, value in (
            ("lift_distance_mm", self.lift_distance_mm),
            ("approach_height_mm", self.approach_height_mm),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 < value <= 500
            ):
                raise ValueError(f"振荡仪 {station_id} 的 {name} 必须大于 0 且不超过 500 mm")
        normalized: dict[str, ShakerHole] = {}
        for hole_id, hole in self.holes.items():
            key = str(hole_id).strip()
            if not key:
                raise ValueError("shaker hole_id must not be empty")
            if key in {AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE}:
                raise ValueError(f"振荡仪孔位 ID {key} 已保留给选孔模式")
            if key in normalized:
                raise ValueError(f"振荡仪孔位 ID 重复：{key}")
            if not isinstance(hole, ShakerHole):
                raise TypeError(f"shaker hole {key} must be a ShakerHole")
            normalized[key] = hole
        if not normalized:
            raise ValueError(f"shaker station {station_id} must define at least one hole")
        object.__setattr__(self, "holes", normalized)
        object.__setattr__(self, "label", str(self.label).strip())

    def inventory_layout(self) -> ShakerLayout:
        return ShakerLayout(
            self.arm.value,
            tuple(
                ShakerSlot(key, hole.coordinate_for(key), hole.place_pose, hole.pick_pose)
                for key, hole in self.holes.items()
            ),
        )

    def hole_at(self, coordinate: str) -> str:
        """Resolve a taught hole by label only. Never infer geometry from its order."""
        coordinate = normalize_coordinate(coordinate)
        matches = [
            key for key, hole in self.holes.items() if hole.coordinate_for(key) == coordinate
        ]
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
        return _raised_pose(self.hole(hole_id).pick_pose, self.lift_distance_mm)

    def approach_pose(self, hole_id: str, *, placing: bool) -> tuple[float, ...]:
        hole = self.hole(hole_id)
        target = hole.place_pose if placing else hole.pick_pose
        return _raised_pose(target, self.approach_height_mm)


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
    arm = shaker_arm(document.get("arm", "left"))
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
            label=str(raw_hole.get("label", "")).strip(),
        )
    return ShakerStation(
        station_id=station_id,
        label=str(document.get("label", "")),
        arm=arm,
        safe_pose=safe_pose,
        holes=holes,
        lift_distance_mm=_config_mm(document, "lift_distance_mm", _DEFAULT_LIFT_DISTANCE_MM),
        approach_height_mm=_config_mm(document, "approach_height_mm", _DEFAULT_APPROACH_HEIGHT_MM),
    )


def _config_mm(document: Mapping[str, object], name: str, default: float) -> float:
    value = document.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"振荡仪 {name} 必须是数值（毫米）")
    try:
        return float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"振荡仪 {name} 必须是数值（毫米）") from exc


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
    if declared_arm is not None and shaker_arm(declared_arm) is not arm:
        raise ValueError(f"shaker taught action {name} belongs to another arm")
    compensation = parameters.get("补偿")
    if isinstance(compensation, Mapping) and compensation.get("mode", "none") != "none":
        raise ValueError(f"shaker taught action {name} cannot use a runtime compensation")
    mode = _parse_motion_mode(parameters.get("模式", "move_l"))
    return _parse_pose(parameters.get("点位"), name), mode


@dataclass(frozen=True, slots=True)
class _TransferState:
    expected: ShakerStep
    hole_id: str
    reservation: tuple[int, str] | None


class ShakerHandler:
    """Execute a complete taught route against one reserved physical hole."""

    _OPERATION = "shaker.transfer"

    def __init__(
        self,
        runtime: DeviceRuntime,
        stations: Mapping[str, ShakerStation] | ShakerStation,
        *,
        velocity_percent: int = 10,
        inventory: ShakerInventory | None = None,
    ) -> None:
        if not 1 <= velocity_percent <= 100:
            raise ValueError("shaker velocity_percent must be between 1 and 100")
        self._runtime = runtime
        if isinstance(stations, ShakerStation):
            stations = {stations.station_id: stations}
        self._stations = dict(stations)
        self._velocity_percent = velocity_percent
        self._inventory = inventory
        self._lease = ExitStack()
        self._plan_locked = False
        self.current: _TransferState | None = None

    def branch(self) -> ShakerHandler:
        """The run owns the inventory lease; each branch owns its own transaction state."""
        child = ShakerHandler(
            self._runtime, self._stations,
            velocity_percent=self._velocity_percent, inventory=self._inventory,
        )
        child._plan_locked = self._plan_locked
        return child

    def begin_run(self, plan: ExecutionPlan) -> None:
        # Check under the same lease that protects the entire transfer, including
        # any earlier pickup from another device. Do not lock unrelated workflows.
        if self._inventory is None:
            return
        stations = frozenset(
            str(item.definition.parameters.get("station_id", "")).strip()
            for _, item in iter_execution_steps(plan)
            if item.definition.type is ActionType.SHAKER_TRANSFER
        )
        if stations:
            self._lease.enter_context(self._inventory.transfer_lease(stations))
            self._plan_locked = True
            check_shaker_plan(plan, self._inventory)

    def end_run(self) -> None:
        self.current = None
        self._lease.close()
        self._plan_locked = False

    def _start(self, step: ShakerStep, station: ShakerStation) -> _TransferState:
        name = step.station_id
        inventory = self._inventory
        if inventory is not None and not self._plan_locked:
            self._lease.enter_context(inventory.inventory_lease())
        slots = stock_for_transfer(inventory, name) if inventory is not None else None
        require_shaker_stock(step, slots)
        if slots is None or inventory is None:
            station.hole(step.hole_id)
            return _TransferState(step, step.hole_id, None)
        layout = inventory.geometry(name)
        if layout != station.inventory_layout():
            raise ValueError(f"振荡仪 {name} 示教已变更，请重新核对库存")
        reservation = inventory.reserve(
            name, layout, step.placing, requested_index=layout.requested_number(step.hole_id)
        )
        index, _ = reservation
        return _TransferState(step, layout.holes[index].hole_id, reservation)

    def __call__(
        self,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> ActionHandlerResult:
        try:
            step = ShakerStep.parse(parameters)
            station = self._stations.get(step.station_id)
            if station is None:
                raise ValueError(f"shaker station is not configured: {step.station_id}")
            if station.arm is not step.arm:
                raise ValueError(f"任务臂别与振荡仪 {step.station_id} 不符")
            following = step.advance(self.current.expected if self.current else None)
            context.checkpoint()
            if self.current is None:
                self.current = self._start(step, station)
                context.log(f"振荡仪 {step.station_id}：选中孔位 {self.current.hole_id}", "info")
            selected = self.current
            hole_id = selected.hole_id
            self._execute_stage(station, hole_id, step, parameters, context)
            if following is None:
                if selected.reservation is not None:
                    assert self._inventory is not None
                    self._inventory.finish(step.station_id, *selected.reservation, step.placing)
                self.current = None
            else:
                self.current = replace(selected, expected=following)
            return context.success(
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                outputs={
                    "operation": step.operation,
                    "station_id": step.station_id,
                    "hole_id": hole_id,
                    "coordinate": station.hole(hole_id).coordinate_for(hole_id),
                    "stage": step.stage,
                },
            )
        except (ActionCancelledError, ActionTimeoutError):
            self.end_run()
            raise
        except (ValueError, sqlite3.Error) as exc:
            self.end_run()
            return context.failure(
                ActionResultCode.OPERATION_REJECTED,
                str(exc),
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
            )
        except Exception as exc:
            self.end_run()
            return context.failure(
                ActionResultCode.DEVICE_OPERATION_FAILED,
                f"shaker transfer failed: {exc}",
                operation=self._OPERATION,
                device_id=ROBOT_SYSTEM,
                error=exc,
            )
        finally:
            if self.current is None and not self._plan_locked:
                self._lease.close()

    def _execute_stage(
        self,
        station: ShakerStation,
        hole_id: str,
        step: ShakerStep,
        parameters: ActionParameters,
        context: ActionExecutionContext,
    ) -> None:
        stage = step.stage
        if stage in {"open", "release", "grip"}:
            gripper = self._resolve_gripper(step.arm, parameters)
            operation = gripper.open if stage in {"open", "release"} else gripper.grip
            context.invoke(f"{self._OPERATION}.{stage}", operation)
            return

        motion = self._runtime.require(ROBOT_SYSTEM, ArmMotion)
        speed = arm_speed_override(parameters)
        options = MotionOptions(
            velocity_percent=self._velocity_percent if speed is None else speed,
            blocking=True,
            connected=False,
            blend_radius=0,
        )

        def move(
            segment: str, pose: tuple[float, ...], mode: MotionMode = MotionMode.LINEAR
        ) -> None:
            # Keep a checkpoint on both sides of every blocking device call.
            target = CartesianPose.from_iterable(pose)
            context.invoke(
                f"{self._OPERATION}.{segment}",
                lambda: motion.move_to_pose(step.arm, target, mode, options),
            )

        if stage == "safe_in":
            move(stage, station.safe_pose)
        elif stage in {"place", "pick"}:
            hole = station.hole(hole_id)
            # The taught mode only applies to transit. Never use joint motion in the hole.
            move(
                f"{stage}.approach",
                station.approach_pose(hole_id, placing=step.placing),
                hole.place_mode if step.placing else hole.pick_mode,
            )
            move(stage, hole.place_pose if step.placing else hole.pick_pose)
        elif stage == "lift":
            move(stage, station.lift_pose(hole_id))
        elif stage == "safe_out":
            # A pick may already have lifted past the approach point. Never descend to it.
            if step.placing or station.lift_distance_mm < station.approach_height_mm:
                move("safe_out.retreat", station.approach_pose(hole_id, placing=step.placing))
            move(stage, station.safe_pose)
        else:
            raise ValueError(f"unsupported shaker stage: {stage}")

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


__all__ = [
    "ShakerHandler",
    "ShakerHole",
    "ShakerStation",
    "load_shaker_stations",
]
