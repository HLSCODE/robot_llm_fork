from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from src.devices import (
    ArmId,
    CartesianPose,
    DeviceCapability,
    DeviceRegistration,
    DeviceRuntime,
    MotionMode,
)
from src.devices.runtime.ids import ROBOT_SYSTEM
from src.domain.action_schema import validate_action_parameters
from src.domain.models import ActionType
from src.execution import ActionExecutionContext, ExecutionControl
from src.execution.handlers.shaker import (
    ShakerHandler,
    ShakerHole,
    ShakerStation,
    load_shaker_stations,
)


class _Robot:
    def __init__(self) -> None:
        self.moves: list[tuple[ArmId, CartesianPose, MotionMode]] = []
        self.gripper: list[tuple[str, ArmId]] = []

    def move_to_pose(self, arm, pose, mode, options=None, *, velocity_percent=None):
        del options, velocity_percent
        self.moves.append((arm, pose, mode))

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
                pick_pose=(0.2, 0.2, 0.25, 0.0, 0.0, 0.0),
            )
        },
    )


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
        result = handler(
            {
                "operation": "place",
                "stage": stage,
                "station_id": "shaker_1",
                "hole_id": "hole_1",
                "arm": "left",
            },
            context,
        )
        assert result.successful, (stage, result.message)

    assert [move[1].to_list() for move in robot.moves] == [
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
        [0.2, 0.2, 0.3, 0.0, 0.0, 0.0],
        [0.1, 0.2, 0.3, 0.0, 0.0, 0.0],
    ]
    assert robot.gripper == [("open", ArmId.LEFT)]
    assert handler.current is None


def test_shaker_pick_lifts_from_pick_point_by_fixed_distance():
    robot = _Robot()
    handler = ShakerHandler(_runtime(robot), {"shaker_1": _station()})
    context = _context()

    for stage in ("open", "safe_in", "pick", "grip", "lift", "safe_out"):
        result = handler(
            {
                "operation": "pick",
                "stage": stage,
                "station_id": "shaker_1",
                "hole_id": "hole_1",
                "arm": "left",
            },
            context,
        )
        assert result.successful, (stage, result.message)

    assert robot.gripper == [("open", ArmId.LEFT), ("close", ArmId.LEFT)]
    assert robot.moves[1][1].to_list() == [0.2, 0.2, 0.25, 0.0, 0.0, 0.0]
    assert robot.moves[2][1].to_list() == [0.2, 0.2, 0.27, 0.0, 0.0, 0.0]
    assert handler.current is None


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
arm = "left"
safe_action = "安全位"
lift_distance_mm = 15

[stations.shaker_1.holes.hole_1]
place_action = "放入点"
pick_action = "夹取点"
""",
        encoding="utf-8",
    )
    stations = load_shaker_stations(path, actions)
    assert stations["shaker_1"].hole("hole_1").place_pose == (0.1, 0.0, 0.2, 0.0, 0.0, 0.0)
    assert stations["shaker_1"].lift_pose("hole_1")[2] == 0.115
