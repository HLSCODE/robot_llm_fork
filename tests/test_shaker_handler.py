from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.application.shaker_choices import ShakerChoices
from src.devices import (
    ArmId,
    CartesianPose,
    DeviceCapability,
    DeviceRegistration,
    DeviceRuntime,
    MotionMode,
    MotionOptions,
)
from src.devices.runtime.ids import ROBOT_SYSTEM
from src.domain.action_schema import validate_action_parameters
from src.domain.holes import AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE
from src.domain.models import ActionType
from src.execution import (
    ActionCancelledError,
    ActionExecutionContext,
    ActionTimeoutError,
    ExecutionControl,
)
from src.execution.handlers.shaker import (
    ShakerHandler,
    ShakerHole,
    ShakerStation,
    load_shaker_stations,
)
from src.persistence.hole_inventory import InventoryRequestError, ShakerInventory


class _Robot:
    def __init__(self) -> None:
        self.moves: list[tuple[ArmId, CartesianPose, MotionMode]] = []
        self.options: list[MotionOptions] = []
        self.gripper: list[tuple[str, ArmId]] = []

    def move_to_pose(self, arm, pose, mode, options=None, *, velocity_percent=None):
        self.moves.append((arm, pose, mode))
        self.options.append(options)

    def open_gripper(self, arm):
        self.gripper.append(("open", arm))

    def close_gripper(self, arm):
        self.gripper.append(("close", arm))

    def move_gripper(self, arm, position):
        del position
        self.gripper.append(("move", arm))

    def close(self):
        return None


def _runtime(robot: _Robot) -> DeviceRuntime:
    runtime = DeviceRuntime()
    runtime.register(
        DeviceRegistration(
            device_id=ROBOT_SYSTEM,
            capabilities=frozenset({DeviceCapability.ARM_MOTION, DeviceCapability.GRIPPER}),
            factory=lambda: robot,
            close=lambda value: value.close(),
        )
    )
    return runtime


def _context() -> ActionExecutionContext:
    return ActionExecutionContext(
        action_name="shaker",
        control=ExecutionControl(),
        timeout_seconds=2,
        log=lambda *_args: None,
    )


def _station() -> ShakerStation:
    return ShakerStation(
        station_id="shaker_1",
        arm=ArmId.LEFT,
        safe_pose=(0.1, 0.2, 0.3, 0.0, 0.0, 0.0),
        lift_distance_mm=20.0,
        holes={
            "hole_1": ShakerHole(
                place_pose=(0.2, 0.2, 0.3, 0.0, 0.0, 0.0),
                pick_pose=(0.21, 0.19, 0.25, 0.1, -0.2, 0.3),
            )
        },
    )


def _step(operation, stage, hole_id="hole_1"):
    return {
        "operation": operation,
        "stage": stage,
        "station_id": "shaker_1",
        "hole_id": hole_id,
        "arm": "left",
    }


def test_shaker_schema_exposes_place_and_pick_with_required_point_keys():
    valid = validate_action_parameters(
        ActionType.SHAKER_TRANSFER,
        {
            "operation": "pick",
            "stage": "open",
            "station_id": "shaker_1",
            "hole_id": "hole_1",
            "arm": "left",
        },
    )
    assert valid.is_valid
    for name in ("station_id", "hole_id"):
        for bad_id in (1, 1.5, True, " "):
            assert not validate_action_parameters(
                ActionType.SHAKER_TRANSFER, {**valid.parameters, name: bad_id}
            ).is_valid
    assert not validate_action_parameters(
        ActionType.SHAKER_TRANSFER,
        {
            "operation": "pick",
            "stage": "pick",
            "station_id": "shaker_1",
            "arm": "left",
        },
    ).is_valid


def test_shaker_place_uses_taught_place_point_and_releases():
    robot = _Robot()
    handler = ShakerHandler(_runtime(robot), {"shaker_1": _station()})
    context = _context()

    for stage in ("safe_in", "place", "release", "safe_out"):
        result = handler(_step("place", stage), context)
        assert result.successful, (stage, result.message)
        if stage == "release":
            assert len(robot.moves) == 3 and robot.gripper == [("open", ArmId.LEFT)]

    assert [move[1].to_list() for move in robot.moves] == [
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
        [0.2, 0.2, 0.35, 0.0, 0.0, 0.0],
        [0.2, 0.2, 0.3, 0.0, 0.0, 0.0],
        [0.2, 0.2, 0.35, 0.0, 0.0, 0.0],
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
    ]
    assert all(mode is MotionMode.LINEAR for _, _, mode in robot.moves)
    assert robot.gripper == [("open", ArmId.LEFT)]
    assert handler.current is None


def test_shaker_pick_lifts_from_pick_point_by_fixed_distance():
    robot = _Robot()
    handler = ShakerHandler(_runtime(robot), {"shaker_1": _station()})
    context = _context()

    for stage in ("open", "safe_in", "pick", "grip", "lift", "safe_out"):
        result = handler(_step("pick", stage), context)
        assert result.successful, (stage, result.message)
        if stage == "grip":
            assert len(robot.moves) == 3 and robot.gripper[-1] == ("close", ArmId.LEFT)

    assert robot.gripper == [("open", ArmId.LEFT), ("close", ArmId.LEFT)]
    assert [move[1].to_list() for move in robot.moves] == [
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
        [0.21, 0.19, 0.30, 0.1, -0.2, 0.3],
        [0.21, 0.19, 0.25, 0.1, -0.2, 0.3],
        [0.21, 0.19, 0.27, 0.1, -0.2, 0.3],
        [0.21, 0.19, 0.30, 0.1, -0.2, 0.3],
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
    ]
    assert all(mode is MotionMode.LINEAR for _, _, mode in robot.moves)
    assert handler.current is None


@pytest.mark.parametrize(
    ("operation", "stages"),
    [
        ("place", ("safe_in", "place", "release", "safe_out")),
        ("pick", ("open", "safe_in", "pick", "grip", "lift", "safe_out")),
    ],
)
def test_joint_teaching_only_affects_transit_to_approach(operation, stages):
    robot = _Robot()
    station = _station()
    hole = replace(station.hole("hole_1"), place_mode=MotionMode.JOINT, pick_mode=MotionMode.JOINT)
    station = replace(station, approach_height_mm=37.5, holes={"hole_1": hole})
    handler = ShakerHandler(_runtime(robot), station, velocity_percent=12)
    for stage in stages:
        params = _step(operation, stage)
        if stage == operation:
            params["velocity_percent"] = 4
        result = handler(params, _context())
        assert result.successful, result.message

    contact = hole.place_pose if operation == "place" else hole.pick_pose
    above = [*contact[:2], contact[2] + 0.0375, *contact[3:]]
    assert robot.moves[1][1].to_list() == pytest.approx(above)
    assert robot.moves[2][1].to_list() == list(contact)
    assert robot.moves[-2][1].to_list() == pytest.approx(above)
    assert robot.moves[1][2] is MotionMode.JOINT
    assert all(mode is MotionMode.LINEAR for _, _, mode in robot.moves[2:])
    assert [o.velocity_percent for o in robot.options[:3]] == [12, 4, 4]
    assert all(o.velocity_percent == 12 for o in robot.options[3:])
    assert all(o.blocking and not o.connected and o.blend_radius == 0 for o in robot.options)


@pytest.mark.parametrize("lift_mm", [50.0, 75.0])
def test_pick_exit_does_not_repeat_or_descend_to_a_cleared_approach(lift_mm):
    robot = _Robot()
    station = replace(_station(), lift_distance_mm=lift_mm, approach_height_mm=50.0)
    handler = ShakerHandler(_runtime(robot), station)
    for stage in ("open", "safe_in", "pick", "grip", "lift", "safe_out"):
        result = handler(_step("pick", stage), _context())
        assert result.successful, result.message
    assert len(robot.moves) == 5
    assert robot.moves[-2][1].to_list() == list(station.lift_pose("hole_1"))
    assert robot.moves[-1][1].to_list() == list(station.safe_pose)


def test_shaker_rejects_wrong_stage_and_station_without_motion():
    robot = _Robot()
    handler = ShakerHandler(_runtime(robot), {"shaker_1": _station()})
    result = handler(
        {
            "operation": "pick",
            "stage": "pick",
            "station_id": "shaker_1",
            "hole_id": "hole_1",
            "arm": "left",
        },
        _context(),
    )
    assert not result.successful
    assert "open" in result.message
    assert robot.moves == []

    missing = handler(
        {
            "operation": "pick",
            "stage": "open",
            "station_id": "missing",
            "hole_id": "hole_1",
            "arm": "left",
        },
        _context(),
    )
    assert not missing.successful
    assert robot.moves == []


def test_shaker_station_file_resolves_two_taught_actions_per_hole(tmp_path: Path):
    actions = [
        SimpleNamespace(
            name="安全位",
            type=ActionType.MOVE,
            parameters={"目标": "机械臂", "臂": "左臂", "模式": "move_l", "点位": [0, 0, 0.3, 0, 0, 0]},
        ),
        SimpleNamespace(
            name="放入点",
            type=ActionType.MOVE,
            parameters={"目标": "机械臂", "臂": "左臂", "模式": "move_l", "点位": [0.1, 0, 0.2, 0, 0, 0]},
        ),
        SimpleNamespace(
            name="夹取点",
            type=ActionType.MOVE,
            parameters={"目标": "机械臂", "臂": "左臂", "模式": "move_l", "点位": [0.1, 0, 0.1, 0, 0, 0]},
        ),
    ]
    path = tmp_path / "stations.toml"
    path.write_text(
        """
[stations.shaker_1]
label = "恒温振荡仪"
arm = "left"
safe_action = "安全位"
lift_distance_mm = 15
approach_height_mm = 42.5

[stations.shaker_1.holes.hole_1]
label = "靠近出口"
coordinate = "b3"
place_action = "放入点"
pick_action = "夹取点"
""",
        encoding="utf-8",
    )
    stations = load_shaker_stations(path, actions)
    assert stations["shaker_1"].hole("hole_1").place_pose == (0.1, 0.0, 0.2, 0.0, 0.0, 0.0)
    assert stations["shaker_1"].lift_pose("hole_1")[2] == 0.115
    assert stations["shaker_1"].approach_pose("hole_1", placing=True)[2] == pytest.approx(0.2425)
    assert stations["shaker_1"].approach_pose("hole_1", placing=False)[2] == pytest.approx(0.1425)
    choices = ShakerChoices(stations)
    assert choices.stations() == [("shaker_1", "恒温振荡仪（左臂）")]
    assert choices.holes("shaker_1")[0] == ("hole_1", "B3 · 靠近出口")
    assert stations["shaker_1"].hole_at("B3") == "hole_1"
    with pytest.raises(ValueError, match="未示教"):
        stations["shaker_1"].hole_at("A1")


@pytest.mark.parametrize("value", ["true", "nan", "inf", "-1", "0", "500.01", '"bad"', "[]"])
def test_invalid_approach_height_rejects_station_file(tmp_path, value):
    path = tmp_path / "stations.toml"
    path.write_text(
        f"""[stations.main]
safe_action = "point"
approach_height_mm = {value}
[stations.main.holes.A1]
place_action = "point"
pick_action = "point"
""",
        encoding="utf-8",
    )
    point = SimpleNamespace(name="point", type=ActionType.MOVE, parameters={"点位": [0] * 6})
    with pytest.raises(ValueError, match="approach_height_mm"):
        load_shaker_stations(path, [point])


def test_shaker_choices_disambiguate_names_and_do_not_offer_unaddressable_remote_holes():
    hole = _station().hole("hole_1")
    with pytest.raises(ValueError, match="已保留"):
        ShakerStation("s", ArmId.LEFT, hole.pick_pose, {REMOTE_SHAKER_HOLE: hole})
    stations = {
        key: ShakerStation(
            key,
            ArmId.LEFT,
            hole.pick_pose,
            {"A1": hole, "hole_1": hole, "custom": hole},
            label="振荡仪",
        )
        for key in ("first", "second")
    }
    choices = ShakerChoices(stations)
    assert len({label for _, label in choices.stations()}) == 2
    assert choices.holes("first") == [
        ("A1", "A1"),
        ("hole_1", "A1 · hole_1"),
        ("custom", "custom"),
        (AUTO_SHAKER_HOLE, "自动选择孔位"),
    ]
    with pytest.raises(ValueError, match="重复映射"):
        stations["first"].hole_at("A1")


def _stock_handler(tmp_path):
    robot = _Robot()
    station = _station()
    other = ShakerHole((0.3, 0.1, 0.2, 0, 0, 0), (0.3, 0.1, 0.25, 0, 0, 0))
    station = replace(station, holes={"hole_7": other, **station.holes})
    layout = station.inventory_layout()
    stock = ShakerInventory(tmp_path, {station.station_id: layout}, simulation=True)
    stock.initialize(station.station_id, layout, {0})
    handler = ShakerHandler(_runtime(robot), station, inventory=stock)
    return handler, stock, station, robot


def _place_step(stage, hole_id=AUTO_SHAKER_HOLE):
    return _step("place", stage, hole_id)


def test_auto_reserves_one_hole_through_safe_exit_and_uses_real_taught_pose(tmp_path):
    handler, stock, station, robot = _stock_handler(tmp_path)
    name = station.station_id
    for stage in ("safe_in", "place", "release", "safe_out"):
        result = handler(_place_step(stage), _context())
        assert result.successful, result.message
        assert result.outputs["hole_id"] == "hole_1" and result.outputs["coordinate"] == "A1"
        if stage != "safe_out":
            assert stock.status(name) == ("10", 1)
            with pytest.raises(InventoryRequestError, match="being used"):
                stock.initialize(name, stock.geometry(name), set(), replace=True)
    assert stock.status(name) == ("11", None)
    assert robot.moves[2][1].to_list() == list(station.holes["hole_1"].place_pose)
    assert robot.moves[1][1] == robot.moves[3][1]
    assert robot.moves[1][1].z_m == pytest.approx(0.35)
    assert handler.current is None
    full = handler(_place_step("safe_in"), _context())
    assert not full.successful and "已满" in full.message
    assert len(robot.moves) == 5
    with stock.inventory_lease():
        assert stock.status(name) == ("11", None)


@pytest.mark.parametrize("stage", ["place", "safe_out"])
@pytest.mark.parametrize("problem", ["cancel", "timeout", "error"])
def test_interruption_at_approach_or_retreat_stops_before_next_motion(
    tmp_path, monkeypatch, stage, problem
):
    handler, stock, station, robot = _stock_handler(tmp_path)
    assert handler(_place_step("safe_in"), _context()).successful
    if stage == "safe_out":
        for previous in ("place", "release"):
            assert handler(_place_step(previous), _context()).successful
    before = len(robot.moves)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        "src.execution.handler_api.time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    context = _context()
    move = robot.move_to_pose

    def interrupt(*args, **kwargs):
        move(*args, **kwargs)
        if problem == "error":
            raise RuntimeError("motion failed")
        if problem == "cancel":
            context.control.cancel()
        else:
            clock.now += context.timeout_seconds

    monkeypatch.setattr(robot, "move_to_pose", interrupt)
    if problem == "error":
        assert not handler(_place_step(stage), context).successful
    else:
        with pytest.raises(ActionCancelledError if problem == "cancel" else ActionTimeoutError):
            handler(_place_step(stage), context)
    assert len(robot.moves) == before + 1
    assert robot.moves[-1][1].z_m == pytest.approx(0.35)
    assert handler.current is None
    assert stock.status(station.station_id) == ("10", 1)


@pytest.mark.parametrize("problem", ["cancel", "error", "wrong_hole", "aborted"])
def test_interrupted_transfer_keeps_unknown_hole_until_physical_review(
    tmp_path, monkeypatch, problem
):
    handler, stock, station, robot = _stock_handler(tmp_path)
    name = station.station_id
    for stage in ("safe_in", "place", "release"):
        assert handler(_place_step(stage), _context()).successful
    if problem == "cancel":
        cancelled = _context()
        cancelled.control.cancel()
        with pytest.raises(ActionCancelledError):
            handler(_place_step("safe_out"), cancelled)
    elif problem == "error":

        def fail(*args, **kwargs):
            raise RuntimeError("move failed")

        monkeypatch.setattr(robot, "move_to_pose", fail)
        assert not handler(_place_step("safe_out"), _context()).successful
    elif problem == "wrong_hole":
        assert not handler(_place_step("safe_out", "hole_7"), _context()).successful
    else:
        handler.end_run()

    reopened = ShakerInventory(tmp_path, {name: station.inventory_layout()}, simulation=True)
    assert reopened.status(name) == ("10", 1)
    next_robot = _Robot()
    restarted = ShakerHandler(_runtime(next_robot), station, inventory=reopened)
    for hole in (AUTO_SHAKER_HOLE, "hole_1"):
        rejected = restarted(_place_step("safe_in", hole), _context())
        assert not rejected.successful and "预留" in rejected.message
    assert not next_robot.moves
    reopened.save_reviewed(name, reopened.geometry(name), reopened.snapshot(name), {0})
    assert restarted(_place_step("safe_in"), _context()).successful
    restarted.end_run()


def test_shaker_layout_change_invalidates_inventory_but_renaming_does_not(tmp_path):
    _, stock, station, _ = _stock_handler(tmp_path)
    key = station.station_id
    renamed = replace(
        station, holes={k: replace(h, label="新名称") for k, h in station.holes.items()}
    )
    assert stock.checked_snapshot(key, renamed.inventory_layout()).slots == "10"
    moved = replace(station.holes["hole_7"], place_pose=(0.23, 0.15, 0.41, 0, 0, 0))
    for changed in (
        replace(station, holes=dict(reversed(station.holes.items()))),
        replace(station, holes={**station.holes, "hole_7": moved}),
        replace(station, arm=ArmId.RIGHT),
    ):
        with pytest.raises(InventoryRequestError, match="盘点"):
            stock.checked_snapshot(key, changed.inventory_layout())
    with pytest.raises(ValueError, match="已保留"):
        replace(station, holes={AUTO_SHAKER_HOLE: moved})


@pytest.mark.parametrize(
    "slots,pending,token",
    [("1", None, None), ("10", 6, "bad"), ("10", 0, None), ("10", None, "bad")],
)
def test_invalid_inventory_blocks_all_motion_and_requires_review(tmp_path, slots, pending, token):
    handler, stock, station, robot = _stock_handler(tmp_path)
    with stock.transaction() as db:
        db.execute("UPDATE racks SET slots=?,pending=?,token=?", (slots, pending, token))
    result = handler(_place_step("safe_in"), _context())
    assert not result.successful and "盘点" in result.message
    assert not robot.moves and not robot.gripper
    key = station.station_id
    stock.save_reviewed(key, stock.geometry(key), stock.snapshot(key), {1})
    assert stock.status(key) == ("01", None)


def test_reversed_operation_cannot_clear_a_reservation(tmp_path):
    _, stock, station, _ = _stock_handler(tmp_path)
    key = station.station_id
    index, token = stock.reserve(key, stock.geometry(key), True)
    with pytest.raises(ValueError, match="不符"):
        stock.finish(key, index, token, False)
    assert stock.status(key) == ("10", index)
