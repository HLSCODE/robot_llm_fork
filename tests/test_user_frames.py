import math

import pytest
from PySide6.QtWidgets import QApplication

from src.gui.views.dialogs import SchemaActionForm
from src.gui.views import user_frames as manager
from src.domain.models import ActionType, ActionDefinition
from src.persistence.tube_racks import TubeRacks
from src.persistence.user_frames import UserFrames


POINTS = [[1.0, 2.0, 3.0], [1.0, 2.1, 3.0], [0.9, 2.0, 3.1]]


def test_management_dialog_saves_renames_recalibrates_and_archives(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    parent = manager.QWidget()
    store = UserFrames(tmp_path / "frames.sqlite3")
    save = manager.FrameDialog(store, "left", points=POINTS, simulation=True, parent=parent)
    monkeypatch.setattr(manager, "ask_text", lambda *args: ("上料架", True))
    save.save()
    key, _ = store.choices("left")[0]
    manage = manager.FrameDialog(store, "left", points=None, simulation=True, parent=parent)
    assert key in manage.detail.text()
    monkeypatch.setattr(manager, "ask_text", lambda *args: ("接收架", True))
    manage.rename()
    assert manage.items.currentText() == "接收架 · v1"
    manage.recalibrate()
    assert manage.start_teaching and manage.teach_target == key
    save.refresh()
    save.items.setCurrentIndex(save.items.findData(key))
    monkeypatch.setattr(manager, "ask_confirmation", lambda *args: True)
    save.save()
    manage.refresh()
    assert manage.items.currentText() == "接收架 · v2"
    manage.archive()
    assert manage.items.count() == 0
    assert store.matrix(key, "left")
    parent.deleteLater()
    app.processEvents()


def test_pinned_revisions_isolate_arms_and_survive_archive(tmp_path):
    path = tmp_path / "frames.sqlite3"
    frames = UserFrames(path)
    key = frames.save("left", "接收架", POINTS)
    original = frames.matrix(key, "left")
    newer = frames.save("left", "接收架", [[0, 0, 0], [1, 0, 0], [0, 1, 0]], previous=key)
    with pytest.raises(ValueError, match="版本已变化"):
        frames.save("left", "接收架", POINTS, previous=key)
    frames.manage(key, new_name="左架")
    assert frames.choices("left") == [(newer, "左架 · v2")]
    with pytest.raises(ValueError):
        frames.matrix(key, "right")
    frames.manage(newer)
    assert not frames.choices("left")
    assert UserFrames(path).matrix(key, "left") == original
    assert frames.matrix(newer, "left") != original
    with pytest.raises(ValueError):
        frames.save("left", "无效", [[0, 0, 0]] * 3)


def test_frame_editor_switch_preserves_physical_target_and_live_read(tmp_path):
    app = QApplication.instance() or QApplication([])
    frames = UserFrames(tmp_path / "frames.sqlite3")
    key = frames.save("left", "架", [[1, 2, 3], [1, 3, 3], [0, 2, 3]])
    target = [1.0, 2.01, 3.0, 0.0, 0.0, math.pi / 2]
    form = SchemaActionForm(
        ActionType.MOVE,
        {"目标": "机械臂", "臂": "左", "模式": "move_l", "点位": target},
        frames=frames,
    )
    combo = form._field_widgets["user_frame"]
    combo.setCurrentIndex(combo.findData(key))
    assert form.parameters()["点位"] == pytest.approx([0.01, 0, 0, 0, 0, 0], abs=1e-6)
    form._field_widgets["点位"]._apply_pose("左", [1.0, 2.02, 3.0, 0.0, 0.0, math.pi / 2])
    assert form.parameters()["点位"][0] == pytest.approx(0.02)
    combo.setCurrentIndex(0)
    assert "user_frame" not in form.parameters()
    assert form.parameters()["点位"] == pytest.approx([1, 2.02, 3, 0, 0, math.pi / 2], abs=1e-6)
    form.deleteLater()
    app.processEvents()


def test_rack_pinned_plane_preserves_reference_z_clearance(tmp_path):
    action = ActionDefinition(
        "a",
        "首孔",
        ActionType.MOVE,
        {"目标": "机械臂", "臂": "左", "模式": "move_j", "点位": [0, 0, 0, 1, 2, 3]},
    )
    racks = TubeRacks(tmp_path / "profile" / "racks", lambda: [action], simulation=True)
    key = racks.frames.save("left", "试管架", POINTS)
    racks.directory.mkdir()
    (racks.directory / "stations.toml").write_text(
        "[specs.s]\nrows=2\ncolumns=2\ncolumn_pitch_mm=20\nrow_pitch_mm=10\n"
        f'[stations.r]\narm="left"\nspec="s"\norigin_action="首孔"\nuser_frame="{key}"\nclearance_mm=30\n',
        encoding="utf8",
    )
    g = racks.geometry("r")
    assert g.pose(0, above=False) == pytest.approx([1, 2, 3, 1, 2, 3])
    assert g.pose(3, above=True) == pytest.approx(
        [1 - 0.01 / math.sqrt(2), 2.02, 3.03 + 0.01 / math.sqrt(2), 1, 2, 3]
    )
    with pytest.raises(ValueError):
        TubeRacks(racks.directory, lambda: [action], simulation=False).geometry("r")
