from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QComboBox
from shiboken6 import isValid

from src.application.shaker_choices import ShakerChoices
from src.devices import ArmId
from src.domain.holes import AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE
from src.domain.models import ActionType
from src.execution.handlers.shaker import ShakerHole, ShakerStation
from src.gui.theme import DARK_COLORS, LIGHT_COLORS, build_palette, build_stylesheet
from src.gui.views.dialogs import ActionConfigDialog, CompensationEditor, SchemaActionForm


@pytest.fixture
def application():
    app = QApplication.instance() or QApplication([])
    yield app
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture
def choices():
    pose = (0.1, 0.1, 0.3, 0, 0, 0)
    hole = ShakerHole(pose, pose, label="孔位 1")
    left = ShakerStation(
        "left_shaker",
        ArmId.LEFT,
        pose,
        {"hole_1": hole, "side": replace(hole, coordinate="A4", label="外圈")},
        label="振荡仪 1",
    )
    right = ShakerStation(
        "right_shaker", ArmId.RIGHT, pose, {"hole_1": replace(hole, coordinate="B2")}
    )
    return ShakerChoices({s.station_id: s for s in (left, right)})


@pytest.mark.parametrize("colors", [LIGHT_COLORS, DARK_COLORS])
def test_station_selection_binds_arm_holes_and_gripper(application, choices, colors):
    dialog = ActionConfigDialog(
        ActionType.SHAKER_TRANSFER,
        shaker_choices=choices,
        tool_choices_reader=lambda kind, arm: [(f"{arm}_tool", f"{arm} {kind}")],
    )
    dialog.setPalette(build_palette(colors))
    dialog.setStyleSheet(build_stylesheet(colors))
    dialog.show()
    try:
        application.processEvents()
        form = dialog.action_form
        fields = form._field_widgets
        station, hole, arm, tool = (fields[k] for k in ("station_id", "hole_id", "arm", "tool_id"))
        assert all(isinstance(combo, QComboBox) for combo in (station, hole, arm, tool))
        assert not arm.isEnabled() and not hole.isEnabled() and not tool.isEnabled()
        assert not arm.currentData() and not station.currentData()
        station.setCurrentIndex(station.findData("left_shaker"))
        assert station.currentText() == "振荡仪 1（左臂）"
        assert "left_shaker" in station.toolTip()
        assert arm.currentData() == "left" and not arm.isEnabled()
        assert hole.isEnabled() and tool.isEnabled() and not hole.currentData()
        assert hole.itemText(hole.findData("side")) == "A4 · 外圈"
        hole.setCurrentIndex(hole.findData("hole_1"))
        assert hole.currentText() == "A1 · 孔位 1"
        assert "hole_1" in hole.toolTip()
        tool.setCurrentIndex(tool.findData("left_tool"))
        assert form.parameters()["tool_id"] == "left_tool"
        station.setCurrentIndex(station.findData("right_shaker"))
        assert arm.currentData() == "right" and not arm.isEnabled()
        assert not hole.currentData() and "hole_id" in form.mark_missing_required_fields()
        assert "hole_1" not in hole.toolTip()
        assert hole.findData("side") == -1
        assert hole.itemText(hole.findData("hole_1")) == "B2 · 孔位 1"
        assert not tool.currentData() and tool.findData("left_tool") == -1
        assert tool.findData("right_tool") >= 0
        hole.setCurrentIndex(hole.findData(AUTO_SHAKER_HOLE))
        assert hole.currentText() == "自动选择孔位"
        assert "盘点库存" in hole.toolTip()
        hole.setCurrentIndex(hole.findData(REMOTE_SHAKER_HOLE))
        assert hole.currentText() == "由远程调用指定"
        assert "必须传入" in hole.toolTip()
        form._variant_combo.setCurrentIndex(form._variant_combo.findData("pick"))
        application.processEvents()
        assert not form.mark_missing_required_fields()
        dialog.name_input.setText("振荡仪取管")
        dialog._validate_and_accept()
        assert dialog.get_action_definition().parameters == {
            "operation": "pick",
            "stage": "open",
            "station_id": "right_shaker",
            "hole_id": REMOTE_SHAKER_HOLE,
            "arm": "right",
        }
    finally:
        dialog.close()
        dialog.deleteLater()


@pytest.mark.parametrize("hole_id", ["side", REMOTE_SHAKER_HOLE, AUTO_SHAKER_HOLE])
def test_shaker_edit_round_trips_ids(application, choices, hole_id):
    params = {
        "operation": "place",
        "stage": "place",
        "station_id": "left_shaker",
        "hole_id": hole_id,
        "arm": "left",
        "tool_id": "grip",
        "velocity_percent": 7,
    }
    form = SchemaActionForm(
        ActionType.SHAKER_TRANSFER,
        params,
        shaker_choices=choices,
        tool_choices_reader=lambda kind, arm: [("grip", "夹爪")],
    )
    assert form.parameters() == params
    assert not form.mark_missing_required_fields()
    form.deleteLater()


def test_missing_or_stale_shaker_choices_do_not_fall_back_to_a_real_hole(application, choices):
    params = {"operation": "pick", "station_id": "left_shaker", "hole_id": "removed"}
    for catalog, missing, message in [
        (None, "station_id", "未配置"),
        (ShakerChoices({}, "缺少示教动作"), "station_id", "加载失败"),
        (choices, "hole_id", "removed"),
    ]:
        form = SchemaActionForm(
            ActionType.SHAKER_TRANSFER, params if catalog is choices else {}, shaker_choices=catalog
        )
        combo = form._field_widgets[missing]
        assert message in combo.currentText() and not combo.currentData()
        assert form.mark_missing_required_fields() == (missing,)
        assert form.field_label(missing) == ("振荡仪工位" if missing == "station_id" else "孔位")
        if catalog and catalog.load_error:
            assert catalog.load_error in combo.toolTip()
        form.deleteLater()

    form = SchemaActionForm(
        ActionType.SHAKER_TRANSFER, {**params, "station_id": "gone"}, shaker_choices=choices
    )
    assert "gone" in form._field_widgets["station_id"].currentText()
    assert "station_id" in form.mark_missing_required_fields()
    assert not form._field_widgets["hole_id"].isEnabled()
    form.deleteLater()


@pytest.mark.parametrize("action_type", [ActionType.SHAKER_TRANSFER, ActionType.MOVE])
def test_closing_before_queued_resize_never_touches_a_deleted_dialog(
    application, choices, action_type
):
    callbacks = []

    class Dialog(ActionConfigDialog):
        def _adjust_to_content(self):
            callbacks.append(isValid(self))
            super()._adjust_to_content()

    dialog = Dialog(action_type, allow_node_output=True, shaker_choices=choices)
    dialog.show()
    application.processEvents()
    assert callbacks == [True]
    if action_type == ActionType.SHAKER_TRANSFER:
        dialog.output_editor.enabled.setChecked(True)
        dialog.output_editor.enabled.setChecked(False)
        dialog.output_editor.enabled.setChecked(True)
    else:
        editor = dialog.action_form.findChild(CompensationEditor, "compensationEditor")
        for mode in ("udp", "vision", "none"):
            editor.mode_combo.setCurrentIndex(editor.mode_combo.findData(mode))
    application.processEvents()
    assert callbacks == [True, True]
    if action_type == ActionType.SHAKER_TRANSFER:
        dialog.output_editor.enabled.setChecked(False)
    else:
        editor.mode_combo.setCurrentIndex(editor.mode_combo.findData("vision"))
    dialog.close()
    dialog.deleteLater()
    application.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    assert not isValid(dialog)
    application.processEvents()
    assert callbacks == [True, True]
