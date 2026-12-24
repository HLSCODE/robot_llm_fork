from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tomllib
from typing import Any

import pytest

from src.domain.models import ActionDefinition, ActionType
from src.persistence.tube_racks import TubeRacks

RackFixture = tuple[TubeRacks, list[ActionDefinition]]


@pytest.fixture
def rack(tmp_path: Path) -> RackFixture:
    (tmp_path / "stations.toml").write_text("""
# Preserve the rest of this file.
[specs.s]
rows = 3
columns = 4
[stations.left]
spec = "s"
arm = "left"
corner_actions = ["A1", "A4", "C1", "C4"]
clearance_mm = 45.0
[stations.left.keep_ja]
world_y_offset_mm = -1
entry_joints_deg = [0, 0, 70, 0, 0, 0, 5]
corner_joints_deg = [[0,1,0,0,0,0,1],[20,1,0,0,0,0,2],[0,11,0,0,0,0,3],[20,11,0,0,0,0,4]]
max_velocity_percent = 3 # site limit
controller_acceleration_percent = 4
[stations.other]
arm = "right"
spec = "s"
corner_actions = ["r1","r2","r3","r4"]
clearance_mm = 53.3
""", encoding="utf-8")
    actions = [
        ActionDefinition(name, name, ActionType.MOVE, {
            "臂": "左", "模式": "move_l", "点位": [x, y, 0, 0, 0, 0],
        })
        for name, x, y in (
            ("A1", 0, 0), ("A4", 0.02, 0), ("C1", 0, 0.01), ("C4", 0.02, 0.01)
        )
    ]
    return TubeRacks(tmp_path, lambda: deepcopy(actions), simulation=False), actions


JOINTS = (
    (0, 0, 0, 0, 0, 0, 10.123456),
    (20, 0, 0, 0, 0, 0, 20),
    (0, 10, 0, 0, 0, 0, 30),
    (20, 10, 0, 0, 0, 0, 40),
)


def test_stage_in_any_order_then_confirm_only_the_selected_calibration(rack: RackFixture) -> None:
    racks, actions = rack
    assert racks.teaching_station("A1") == "left"
    assert racks.teaching_station("r1") is None
    assert racks.teaching_station("unrelated") is None
    path = racks.directory / "stations.toml"
    original_mode = path.stat().st_mode
    original = path.read_bytes()
    geometry, old = racks.station("left")
    racks.initialize("left", geometry, {11})
    racks.reserve("left", geometry, False, requested_index=12)
    stock = racks.snapshot("left")
    for index in (3, 1, 3, 0):
        update = racks.stage_corner("left", actions[index], JOINTS[index])
        assert update is None
    update = racks.stage_corner("left", actions[2], JOINTS[2])
    assert update is not None
    assert update.geometry == geometry
    assert update.calibration.corner_joints_deg == JOINTS
    assert update.calibration.world_y_offset_mm == 0
    assert path.read_bytes() == original
    assert racks.station("left") == (geometry, old)
    backup = racks.confirm_teaching(update)
    assert backup.read_bytes() == original
    assert path.stat().st_mode == original_mode
    assert racks.station("left") == (geometry, update.calibration)
    expected = tomllib.loads(original.decode())
    expected["stations"]["left"]["keep_ja"].update(
        world_y_offset_mm=0, corner_joints_deg=[list(q) for q in JOINTS],
    )
    assert tomllib.loads(path.read_text()) == expected
    assert "# site limit" in path.read_text()
    assert racks.snapshot("left") == stock
    assert racks.stage_corner("left", actions[0], JOINTS[0]) is None


def test_confirming_one_rack_keeps_the_other_racks_partial_readings(rack: RackFixture) -> None:
    racks, actions = rack
    path = racks.directory / "stations.toml"
    settings = path.read_text().split("[stations.left.keep_ja]")[1].split("[stations.other]")[0]
    path.write_text(path.read_text() + "[stations.other.keep_ja]" + settings)
    left = actions.copy()
    right = [
        ActionDefinition(f"r{i}", f"r{i}", ActionType.MOVE, {**a.parameters, "臂": "右"})
        for i, a in enumerate(left, 1)
    ]
    actions.extend(right)
    racks.stage_corner("other", right[0], JOINTS[0])
    for action, joints in zip(left, JOINTS, strict=True):
        update = racks.stage_corner("left", action, joints)
    assert update is not None
    racks.confirm_teaching(update)
    for i in (1, 2, 3):
        update = racks.stage_corner("other", right[i], JOINTS[i])
    assert update is not None and update.station == "other"


@pytest.mark.parametrize("change", ["configuration", "pose", "manual", "busy"])
def test_no_stale_or_busy_teaching_commit(rack: RackFixture, change: str) -> None:
    from contextlib import nullcontext

    racks, actions = rack
    path = racks.directory / "stations.toml"
    for action, joints in zip(actions, JOINTS, strict=True):
        update = racks.stage_corner("left", action, joints)
    assert update is not None
    if change == "configuration":
        path.write_text(path.read_text().replace("45.0", "42.0"))
    elif change == "pose":
        actions[0].parameters["点位"][0] = 0.001
    elif change == "manual":
        racks.stage_corner("left", actions[0], None)
    before = path.read_bytes()
    with racks.inventory_lease() if change == "busy" else nullcontext():
        with pytest.raises(ValueError):
            racks.confirm_teaching(update)
    assert path.read_bytes() == before


def test_simulation_cannot_supply_physical_rack_angles(rack: RackFixture) -> None:
    racks, actions = rack
    simulation = TubeRacks(racks.directory, racks.actions, simulation=True)
    assert simulation.teaching_station("A1") is None
    with pytest.raises(ValueError):
        simulation.stage_corner("left", actions[0], JOINTS[0])


def test_partial_recapture_cannot_reserve_even_if_the_old_pose_still_matches(
    rack: RackFixture,
) -> None:
    racks, actions = rack
    geometry = racks.geometry("left")
    racks.initialize("left", geometry, {0})
    racks.stage_corner("left", actions[0], JOINTS[0])
    with pytest.raises(ValueError, match="四角"):
        racks.reserve("left", geometry, False)
    assert racks.status("left") == ("100000000000", None)


@pytest.mark.parametrize("outcome", ["confirm", "decline", "manual", "cancel", "fk_failure"])
def test_base_action_edit_reteaches_only_four_confirmed_live_reads(
    rack: RackFixture, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from types import SimpleNamespace
    from time import monotonic, sleep
    from unittest.mock import Mock
    from PySide6.QtWidgets import QApplication, QWidget
    from src.application.composition import CompositionService
    from src.application.services import RobotQueryService
    from src.devices.runtime.arm_models import ArmId, ArmState, CartesianPose, JointVector
    from src.gui.controllers.main_window import MainWindow
    from src.gui.views.dialogs import ActionConfigDialog
    from src.persistence.storage import JsonCompositionRepository

    app = QApplication.instance() or QApplication([])
    racks, actions = rack
    repo = JsonCompositionRepository(actions_directory=racks.directory / "actions")
    repo.save_actions(actions)
    composition = CompositionService(repo)
    racks.actions = composition.list_actions
    controller = Mock()
    robot = Mock(read_rack_corner=Mock(), check_rack_calibration=Mock())
    controller.get_if_ready.return_value = robot
    if outcome == "fk_failure":
        robot.check_rack_calibration.side_effect = ValueError("FK mismatch")
    services = Mock(simulation=False, racks=racks, composition=composition,
                    robot_query=RobotQueryService(controller), user_frames=racks.frames)
    services.execution.snapshot.return_value.active = False
    services.vision.list_station_choices.return_value = []
    window = QWidget()
    window._services = services
    window.settings = SimpleNamespace(robot=SimpleNamespace(provider="tianji"))
    window._notifications = Mock()
    window.action_library_view = Mock()
    window._collect_action_names = lambda: {action.name for action in actions}
    window._camera_choices = Mock()
    window._read_current_arm_joints_for_form = Mock(side_effect=AssertionError("second read"))
    window._read_current_arm_pose_for_form = Mock(return_value=[0.0] * 6)
    window._save_rack_corner = lambda *args: MainWindow._save_rack_corner(window, *args)
    monkeypatch.setattr("src.gui.views.dialogs.ask_confirmation", lambda *_: True)
    monkeypatch.setattr("src.gui.views.dialogs.show_warning", lambda *args: pytest.fail(str(args)))
    monkeypatch.setattr("src.gui.controllers.main_window.ask_confirmation",
                        lambda *_: outcome != "decline", raising=False)
    original = (racks.directory / "stations.toml").read_bytes()

    def edit(dialog: Any) -> bool:
        field = dialog.action_form._field_widgets["点位"]
        field.read_button.click()
        deadline = monotonic() + 2
        while not field.read_button.isEnabled() and monotonic() < deadline:
            app.processEvents()
            sleep(0.005)
        assert field.read_button.isEnabled()
        if i == 3 and outcome == "cancel":
            dialog.reject()
            return False
        if i == 3 and outcome == "manual":
            field.input.setText("[0.021, 0.01, 0, 0, 0, 0]")
        dialog._validate_and_accept()
        return bool(dialog.result())

    monkeypatch.setattr(ActionConfigDialog, "exec", edit)
    for i, action in enumerate(actions):
        window.action_library_view.selected_action.return_value = action
        pose = list(action.parameters["点位"])
        pose[2] = 0.001
        robot.read_rack_corner.return_value = ArmState(
            ArmId.LEFT, CartesianPose.from_iterable(pose), JointVector(JOINTS[i])
        )
        MainWindow.edit_action(window)
        app.processEvents()
        if i < 3 or outcome != "confirm":
            assert (racks.directory / "stations.toml").read_bytes() == original
    assert repo.load_actions()[0].parameters["点位"][2] == 0.001
    assert repo.load_actions()[3].parameters["点位"][2] == (
        0 if outcome in {"cancel", "manual"} else 0.001
    )
    if outcome == "confirm":
        _, installed = racks.station("left")
        assert installed is not None
        assert installed.corner_joints_deg == JOINTS
        assert installed.world_y_offset_mm == 0
    window.deleteLater()
    app.processEvents()


def test_retry_invalidates_the_old_sample_even_if_the_second_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import monotonic, sleep
    from PySide6.QtWidgets import QApplication
    from src.devices.runtime.arm_models import ArmId, ArmState, CartesianPose, JointVector
    from src.gui.views.dialogs import PoseEditor

    app = QApplication.instance() or QApplication([])
    sample = ArmState(ArmId.LEFT, CartesianPose.from_iterable([0]*6), JointVector(JOINTS[0]))
    readings = iter([sample, None])
    editor = PoseEditor(pose_reader=lambda _: next(readings))
    monkeypatch.setattr("src.gui.views.dialogs.ask_confirmation", lambda *_: True)
    monkeypatch.setattr("src.gui.views.dialogs.show_warning", lambda *_: None)
    for expected in (JOINTS[0], None):
        editor.read_button.click()
        deadline = monotonic() + 2
        while not editor.read_button.isEnabled() and monotonic() < deadline:
            app.processEvents()
            sleep(0.005)
        assert editor.read_button.isEnabled()
        assert editor.captured_joints == expected
    editor.deleteLater()
    app.processEvents()
