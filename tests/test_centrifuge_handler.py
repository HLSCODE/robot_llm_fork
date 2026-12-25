from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.application import create_application_services
from src.configuration.data_paths import ApplicationDataPaths
from src.configuration.settings import ApplicationSettings
from src.devices import (
    ArmId,
    CartesianPose,
    DeviceCapability,
    DeviceRegistration,
    DeviceRuntime,
    MotionMode,
    RobotOperationError,
)
from src.devices.runtime.ids import ROBOT_SYSTEM
from src.domain.action_schema import validate_action_parameters
from src.domain.models import ActionDefinition, ActionType, SequenceItem
from src.execution import (
    ActionExecutionContext,
    ActionResultCode,
    ExecutionControl,
    ExecutionEventType,
    ExecutionState,
)
from src.execution.handlers.centrifuge import CentrifugeHandler, CentrifugePoints
from src.persistence.storage import JsonCompositionRepository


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
            "centrifuge_lift_exit": pose,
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


def test_rejected_motion_logs_exact_transfer_stage_without_changing_result(caplog):
    class RejectSecondMove(_Robot):
        def move_to_pose(self, arm, pose, mode, options=None, *, velocity_percent=None):
            super().move_to_pose(arm, pose, mode, options)
            if len(self.moves) == 2:
                raise RobotOperationError("move_to_pose", arm, detail="Controller rejected linear trajectory")

    robot = RejectSecondMove()
    handler = CentrifugeHandler(_runtime(robot), _points())
    context = _context()
    route = {"route": "centrifuge_pick", "arm": "right"}
    for stage in ("open", "centrifuge_via"):
        assert handler({**route, "stage": stage}, context).successful

    context.action_name = "离心机-取-离心机提取位"
    result = handler({**route, "stage": "centrifuge_lift"}, context)
    assert result.code is ActionResultCode.OPERATION_REJECTED
    assert result.operation == "centrifuge.transfer"
    assert "Controller rejected" not in result.message
    assert len(robot.moves) == 2
    assert caplog.text.count("Controller rejected linear trajectory") == 1
    assert any(
        context.action_name in message and "arm=right" in message
        and "route=centrifuge_pick" in message and "stage=centrifuge_lift" in message
        for message in caplog.messages
    )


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


@pytest.fixture
def pick_station(tmp_path):
    defaults = ApplicationSettings.defaults()
    settings = replace(defaults, data=replace(defaults.data, robot_data_dir=str(tmp_path)))
    profile = settings.robot_profile_id()
    paths = ApplicationDataPaths.from_settings(settings.data, profile)
    points = paths.profile_root / "centrifuge" / "points.toml"
    points.parent.mkdir(parents=True)
    points.write_text(
        '[right.points]\ncentrifuge_via = "via"\ncentrifuge_lift = "lift"\n'
        'centrifuge_pick = "pick"\ncentrifuge_lift_exit = "lift"\ncentrifuge_via_exit = "via"\n',
        encoding="utf-8",
    )
    JsonCompositionRepository(
        actions_directory=paths.actions_directory, robot_profile_id=profile,
    ).save_actions([
        ActionDefinition(
            name, name, ActionType.MOVE,
            {"臂": "右", "模式": "move_l", "点位": [0.3, 0, z, 0, 0, 0]}, profile,
        )
        for name, z in (("via", 0.6), ("lift", 0.5), ("pick", 0.4))
    ])
    app = create_application_services(settings, simulation=True)
    try:
        yield app, points
    finally:
        app.devices.shutdown_all()


def _pick_entries():
    return [
        SequenceItem.from_definition(ActionDefinition(
            stage, stage, ActionType.CENTRIFUGE_TRANSFER,
            {"route": "centrifuge_pick", "arm": "right", "stage": stage},
        ))
        for stage in (
            "open", "centrifuge_via", "centrifuge_lift", "centrifuge_pick",
            "grip", "centrifuge_lift_exit", "centrifuge_via_exit",
        )
    ]


def test_pick_refreshes_taught_points_at_each_open_and_keeps_them_until_exit(pick_station):
    app, _ = pick_station
    heights = []

    def teach_via(z):
        action = app.composition.get_action("via")
        action.parameters["点位"][2] = z
        app.composition.update_action("via", action, origin="test")

    def observe(event):
        if event.event_type is ExecutionEventType.STEP_COMPLETED:
            stage = event.item.definition.parameters["stage"]
            if stage == "open" and not heights:
                teach_via(0.7)
            if stage.startswith("centrifuge_"):
                heights.append(app.robot_query.read_state("right").pose.z_m)

    teach_via(0.65)
    result = app.execution.start_entries(
        _pick_entries() + _pick_entries(), origin="test", listener=observe,
    ).wait(5)
    assert result.state is ExecutionState.SUCCEEDED, result.error
    assert heights == [0.65, 0.5, 0.4, 0.5, 0.65, 0.7, 0.5, 0.4, 0.5, 0.7]


def test_invalid_remapping_does_not_reuse_old_points_and_recovers_without_restart(pick_station):
    app, points = pick_station
    original = points.read_text(encoding="utf-8")
    points.write_text(original.replace('"pick"', '"missing"'), encoding="utf-8")
    failed = app.execution.start_entries(_pick_entries(), origin="test").wait(5)
    assert failed.state is ExecutionState.FAILED
    assert "missing" in failed.error
    assert app.robot_query.read_state("right").pose.z_m == 0

    points.write_text(original, encoding="utf-8")
    recovered = app.execution.start_entries(_pick_entries(), origin="test").wait(5)
    assert recovered.state is ExecutionState.SUCCEEDED, recovered.error
    assert app.robot_query.read_state("right").pose.z_m == 0.6


def test_incomplete_pick_is_rejected_before_opening_gripper():
    robot = _Robot()
    poses = dict(_points().poses)
    del poses["centrifuge_lift_exit"]
    handler = CentrifugeHandler(_runtime(robot), CentrifugePoints(poses))
    result = handler(_pick_entries()[0].definition.parameters, _context())
    assert not result.successful
    assert "centrifuge_lift_exit" in result.message
    assert robot.gripper == []
    assert robot.moves == []
