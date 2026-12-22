from __future__ import annotations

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
from src.execution.handlers.centrifuge import CentrifugeHandler, CentrifugePoints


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
        action_name="centrifuge",
        control=ExecutionControl(),
        timeout_seconds=2,
        log=lambda *_args: None,
    )


def _points() -> CentrifugePoints:
    pose = (0.1, 0.2, 0.3, 0.0, 0.0, 0.0)
    return CentrifugePoints(
        {
            "centrifuge_via": pose,
            "centrifuge_front": pose,
            "centrifuge_bottom": pose,
            "centrifuge_front_exit": pose,
            "centrifuge_via_exit": pose,
            "centrifuge_lift": pose,
            "centrifuge_pick": pose,
        }
    )


def test_centrifuge_schema_exposes_two_routes_and_stage_validation():
    first = validate_action_parameters(
        ActionType.CENTRIFUGE_TRANSFER,
        {"route": "centrifuge_place", "stage": "centrifuge_via", "arm": "left", "tool_id": "gripper"},
    )
    assert first.is_valid
    assert validate_action_parameters(
        ActionType.CENTRIFUGE_TRANSFER,
        {"route": "centrifuge_pick", "stage": "not-a-stage", "arm": "right"},
    ).is_valid is False


def test_centrifuge_place_requires_order_and_releases_gripper():
    robot = _Robot()
    handler = CentrifugeHandler(_runtime(robot), _points())
    context = _context()

    stages = [
        "centrifuge_via",
        "centrifuge_front",
        "centrifuge_bottom",
        "release",
        "centrifuge_front_exit",
        "centrifuge_via_exit",
    ]
    for stage in stages:
        result = handler(
            {"route": "centrifuge_place", "stage": stage, "arm": "left", "tool_id": "gripper"},
            context,
        )
        assert result.successful, (stage, result.message)

    assert len(robot.moves) == 5
    assert robot.gripper == [("open", ArmId.LEFT)]
    assert handler.current is None


def test_wrong_stage_and_missing_point_are_rejected_without_motion():
    robot = _Robot()
    handler = CentrifugeHandler(_runtime(robot), _points())
    result = handler(
        {"route": "centrifuge_place", "stage": "centrifuge_front", "arm": "left", "tool_id": "gripper"},
        _context(),
    )
    assert not result.successful
    assert "centrifuge_via" in result.message
    assert robot.moves == []

    missing = CentrifugeHandler(_runtime(robot), CentrifugePoints({}))
    assert missing(
        {"route": "centrifuge_place", "stage": "centrifuge_via", "arm": "left", "tool_id": "gripper"},
        _context(),
    ).successful is False
    assert robot.moves == []


def test_points_can_be_loaded_from_taught_actions():
    actions = [
        SimpleNamespace(name="离心机放管前后中间位置_L_L", type=ActionType.MOVE,
                        parameters={"目标": "机械臂", "臂": "左", "模式": "move_l",
                                    "点位": [0.1, 0.2, 0.3, 0, 0, 0]}),
    ]
    points = CentrifugePoints.from_actions(
        actions,
        {"centrifuge_via": "离心机放管前后中间位置_L_L"},
        arm="left",
    )
    assert points.pose("centrifuge_via") == (0.1, 0.2, 0.3, 0.0, 0.0, 0.0)
