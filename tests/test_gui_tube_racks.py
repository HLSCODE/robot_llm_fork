import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.domain.models import ActionDefinition, ActionType
from src.gui.views import tube_racks as view
from src.gui.theme import DARK_COLORS, LIGHT_COLORS, build_palette, build_stylesheet
from src.persistence.tube_racks import TubeRacks


@pytest.fixture
def racks(tmp_path):
    (tmp_path / "stations.toml").write_text(
        "[specs.small]\nrows = 3\ncolumns = 4\n\n"
        "[specs.large]\nrows = 10\ncolumns = 10\n\n"
        "[stations.tube_rack]\nlabel = \"Tube rack\"\narm = \"left\"\n"
        "spec = \"small\"\nclearance_mm = 35\n"
        "corner_actions = [\"rack_a1\", \"rack_a4\", \"rack_c1\", \"rack_c4\"]\n\n"
        "[stations.spare]\nlabel = \"Spare rack\"\narm = \"left\"\n"
        "spec = \"small\"\nclearance_mm = 35\n"
        "corner_actions = [\"rack_a1\", \"rack_a4\", \"rack_c1\", \"rack_c4\"]\n",
        encoding="utf-8",
    )
    actions = [
        ActionDefinition(
            name,
            name,
            ActionType.MOVE,
            {
                "臂": "左",
                "模式": "move_l",
                "点位": list(pose),
            },
        )
        for name, pose in (
            ("rack_a1", (0.00, 0.00, 0.10, 0, 0, 0)),
            ("rack_a4", (0.00, 0.045, 0.10, 0, 0, 0)),
            ("rack_c1", (0.030, 0.00, 0.10, 0, 0, 0)),
            ("rack_c4", (0.030, 0.045, 0.10, 0, 0, 0)),
        )
    ]
    return TubeRacks(tmp_path, lambda: actions, simulation=True)


def test_review_is_explicit_isolated_and_survives_reopening(racks, monkeypatch):
    app = QApplication.instance() or QApplication([])
    dialog = view.TubeRackDialog(racks, simulation=True, running=lambda: False)
    monkeypatch.setattr(view, "ask_confirmation", lambda *_: False)
    assert "仿真库存" in dialog.windowTitle()
    assert not dialog.save.isEnabled()
    dialog.empty.click()
    dialog.rack_view.hole_requested.emit(0, 1)
    dialog.selector.setCurrentIndex(1)
    assert dialog.selector.currentData() == "tube_rack"
    dialog.save.click()
    assert racks.snapshot("tube_rack") is None
    assert not racks.database.exists()
    monkeypatch.setattr(view, "ask_confirmation", lambda *_: True)
    dialog.save.click()
    assert racks.status("tube_rack") == ("01" + "0" * 10, None)
    dialog.selector.setCurrentIndex(1)
    assert dialog.grid.slots == [None] * 12
    assert not dialog.save.isEnabled()
    dialog.selector.setCurrentIndex(0)
    assert dialog.grid.slots[1] is True
    assert dialog.grid.headerData(26, Qt.Orientation.Vertical) == "AA"
    dialog.deleteLater()
    app.processEvents()


def test_pending_and_changed_layout_require_new_review(racks, monkeypatch):
    app = QApplication.instance() or QApplication([])
    geometry = racks.geometry("tube_rack")
    racks.initialize("tube_rack", geometry, set())
    racks.reserve("tube_rack", geometry, True)
    active = [True]
    dialog = view.TubeRackDialog(racks, simulation=True, running=lambda: active[0])
    dialog.rack_view.hole_requested.emit(0, 0)
    assert not dialog.full.isEnabled() and dialog.grid.slots[0] is None
    active[0] = False
    dialog._check_running()
    assert not dialog.save.isEnabled()
    dialog.rack_view.hole_requested.emit(0, 0)
    monkeypatch.setattr(view, "ask_confirmation", lambda *_: True)
    warnings = []
    monkeypatch.setattr(view, "show_warning", lambda *args: warnings.append(args[-1]))
    with racks.inventory_lease():
        dialog.save.click()
    assert warnings and racks.status("tube_rack")[1] == 0
    path = racks.directory / "stations.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace('spec = "small"', 'spec = "large"'),
        encoding="utf-8",
    )
    dialog.save.click()
    assert "changed" in warnings[-1]
    dialog.reload_button.click()
    assert dialog.grid.slots == [None] * 100
    dialog.full.click()
    dialog.save.click()
    assert racks.status("tube_rack") == ("1" * 100, None)
    dialog.deleteLater()
    app.processEvents()


def test_stale_draft_cannot_replace_later_inventory(racks):
    geometry = racks.geometry("tube_rack")
    racks.initialize("tube_rack", geometry, set())
    before = racks.snapshot("tube_rack")
    index, token = racks.reserve("tube_rack", geometry, True)
    racks.finish("tube_rack", index, token, True)
    with pytest.raises(ValueError, match="reload"):
        racks.save_reviewed("tube_rack", geometry, before, {2})
    assert racks.status("tube_rack") == ("1" + "0" * 11, None)


@pytest.mark.parametrize("colors", [LIGHT_COLORS, DARK_COLORS], ids=["light", "dark"])
def test_compact_layout_supports_mouse_and_keyboard(racks, colors):
    app = QApplication.instance() or QApplication([])
    dialog = view.TubeRackDialog(racks, simulation=True, running=lambda: False)
    dialog.setPalette(build_palette(colors))
    dialog.setStyleSheet(build_stylesheet(colors))
    dialog.resize(480, 360)
    dialog.show()
    app.processEvents()
    dialog.empty.click()
    face = dialog.rack_view
    layout = face.face_layout()
    QTest.mouseClick(face, Qt.MouseButton.LeftButton, pos=layout.plate.topLeft().toPoint())
    assert not any(dialog.grid.slots)
    QTest.mouseClick(
        face,
        Qt.MouseButton.LeftButton,
        pos=layout.center(1, 2).toPoint(),
    )
    assert dialog.grid.slots[6] is True
    QTest.keyClick(face, Qt.Key.Key_Space)
    assert dialog.grid.slots[6] is False
    assert dialog.save.geometry().right() <= dialog.content.width()
    QTest.keyClick(face, Qt.Key.Key_Right)
    QTest.keyClick(face, Qt.Key.Key_Space)
    assert dialog.grid.slots[7] is True
    assert not dialog.grab().isNull()
    dialog.deleteLater()
    app.processEvents()


def test_last_hole_on_scrolled_unequal_pitch_rack(racks):
    app = QApplication.instance() or QApplication([])
    catalog = racks.directory / "stations.toml"
    catalog.write_text(
        catalog.read_text(encoding="utf-8")
        .replace("rows = 3", "rows = 100")
        .replace("columns = 4", "columns = 100"),
        encoding="utf-8",
    )
    dialog = view.TubeRackDialog(racks, simulation=True, running=lambda: False)
    dialog.show()
    app.processEvents()
    face = dialog.rack_view
    layout = face.face_layout()
    assert layout.dx == pytest.approx(1.5 * layout.dy)
    target = layout.center(99, 99).toPoint()
    area = face.scroll_area
    area.ensureVisible(target.x(), target.y())
    app.processEvents()
    assert area.viewport().rect().contains(face.mapTo(area.viewport(), target))
    QTest.mouseClick(face, Qt.MouseButton.LeftButton, pos=target)
    assert face.current == (99, 99)
    assert dialog.grid.slots[-1] is True and dialog.grid.slots.count(None) == 9999
    assert layout.radius * 2 >= 30
    face.zoom(1.25)
    assert face.face_layout().radius == pytest.approx(layout.radius * 1.25)
    face.zoom(0.8)
    assert face.face_layout().radius == pytest.approx(layout.radius)
    face.fit_window()
    app.processEvents()
    assert area.horizontalScrollBar().maximum() == area.verticalScrollBar().maximum() == 0
    face.restore_default_zoom()
    app.processEvents()
    assert face.face_layout().radius == pytest.approx(layout.radius)
    assert face.current == (99, 99) and dialog.grid.slots[-1] is True
    assert racks.snapshot("tube_rack") is None
    dialog.deleteLater()
    app.processEvents()
