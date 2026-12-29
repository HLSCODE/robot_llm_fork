from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFont, QFontDatabase

from src.domain.models import ActionDefinition, ActionType, SequenceItem
from src.domain.outputs import NodeOutput
from src.gui.theme import DARK_COLORS, LIGHT_COLORS, build_palette, build_stylesheet
from src.gui.views.action_tree import ActionCategoryTree
from src.gui.views.dialogs import ActionConfigDialog
from src.gui.views.node_output import NodeOutputEditor
from src.gui.views.workflow_canvas.items import WorkflowNodeItem
from src.gui.views import WorkflowCanvasWidget


@pytest.fixture
def application():
    app = QApplication.instance() or QApplication([])
    yield app
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_output_editor_is_opt_in_and_roundtrips(application):
    editor = NodeOutputEditor()
    assert editor.value() is None and editor.details.isHidden()
    editor.enabled.setChecked(True)
    editor.name.setText("tube")
    editor.field.setEditText("/height")
    editor.mode.setCurrentIndex(editor.mode.findData("all"))
    editor.required.setChecked(False)
    expected = NodeOutput("tube", "/height", "all", False)
    assert editor.value() == expected
    restored = NodeOutputEditor(expected)
    assert restored.value() == expected
    restored.enabled.setChecked(False)
    assert restored.value() is None


@pytest.mark.parametrize(
    "action_type,allow,shown",
    [
        (ActionType.WAIT, True, False),
        (ActionType.MOVE, True, False),
        (ActionType.VISION_RELOCALIZE, False, False),
        (ActionType.VISION_RELOCALIZE, True, True),
        (ActionType.VISION_MENISCUS, True, True),
        (ActionType.SHAKER_TRANSFER, True, True),
    ],
)
def test_only_output_capable_workflow_nodes_show_export_controls(
    application, action_type, allow, shown
):
    dialog = ActionConfigDialog(action_type, allow_node_output=allow)
    assert (dialog.output_editor is not None) is shown
    dialog.close()
    dialog.deleteLater()


def test_shaker_output_offers_actual_hole_and_not_vision_fields(application):
    editor = NodeOutputEditor(action_type=ActionType.SHAKER_TRANSFER)
    assert editor.field.findData("/frames_processed") < 0
    assert editor.field.findData("/hole_id") >= 0
    editor.enabled.setChecked(True)
    editor.field.setCurrentIndex(editor.field.findData("/coordinate"))
    assert editor.value() == NodeOutput("shaker_result", "/coordinate")
    editor.deleteLater()


def test_meniscus_editor_uses_logical_camera_and_offers_measurement_fields(application):
    dialog = ActionConfigDialog(
        ActionType.VISION_MENISCUS,
        allow_node_output=True,
        camera_choices_reader=lambda arm: [("right", "右臂")] if arm is None else [],
    )
    camera = dialog.action_form._field_widgets["camera_name"]
    camera.setCurrentIndex(camera.findData("right"))
    assert dialog.action_form.parameters() == {
        "simulate_detection": False,
        "simulation_result": "random",
        "camera_name": "right",
        "upright": False,
        "on_not_detected": "unknown",
    }
    fallback = dialog.action_form._field_widgets["on_not_detected"]
    for value in ("refill", "sufficient"):
        fallback.setCurrentIndex(fallback.findData(value))
        assert dialog.action_form.parameters()["on_not_detected"] == value
    for field in (
        "height_px",
        "diameter_px",
        "threshold_px",
        "refill",
        "sufficient",
        "fallback_used",
        "simulated",
        "method",
        "result",
        "score",
    ):
        assert dialog.output_editor.field.findData("/" + field) >= 0
    dialog.close()
    dialog.deleteLater()


def test_simulated_detection_can_be_saved_without_camera_and_requires_one_when_unchecked(
    application,
):
    dialog = ActionConfigDialog(
        ActionType.VISION_MENISCUS, {"name": "液面"}, camera_choices_reader=lambda arm: []
    )
    form = dialog.action_form
    fields = form._field_widgets
    assert fields["simulation_result"].isHidden()
    assert form.mark_missing_required_fields() == ("camera_name",)
    fields["simulate_detection"].click()
    assert not fields["simulation_result"].isHidden()
    assert fields["simulation_result"].currentData() == "random"
    assert not form.mark_missing_required_fields()
    assert not fields["camera_name"].property("validationState")
    assert "camera_name" not in form.parameters()
    dialog._validate_and_accept()
    assert dialog.result()
    definition = dialog.get_action_definition()
    assert definition.parameters["simulate_detection"] is True
    dialog.deleteLater()

    restored = ActionConfigDialog(ActionType.VISION_MENISCUS, definition.to_dict())
    form = restored.action_form
    toggle = form._field_widgets["simulate_detection"]
    assert toggle.isChecked() and not form._field_widgets["camera_name"].isEnabled()
    toggle.click()
    assert form._field_widgets["simulation_result"].isHidden()
    assert form.mark_missing_required_fields() == ("camera_name",)
    restored.deleteLater()


def test_meniscus_simulation_retains_measurement_settings(application):
    params = {"camera_name": "right", "upright": True, "on_not_detected": "sufficient"}
    dialog = ActionConfigDialog(
        ActionType.VISION_MENISCUS,
        {"name": "检测", "parameters": params},
        camera_choices_reader=lambda arm: [("right", "右臂")],
        allow_node_output=True,
    )
    form = dialog.action_form
    choice = form._field_widgets["simulation_result"]
    for step, checked in enumerate((True, False, True)):
        form._field_widgets["simulate_detection"].click()
        if step == 0:
            choice.setCurrentIndex(choice.findData("refill"))
        for name in params:
            assert form._field_widgets[name].isEnabled() is not checked
            assert form._field_widgets[name].isHidden() is checked
        assert form.parameters() == {
            **params, "simulate_detection": checked, "simulation_result": "refill",
        }
        assert dialog.output_editor.enabled.isEnabled()
    dialog.deleteLater()


@pytest.mark.parametrize("mode, label", [
    ("random", "随机返回"),
    ("refill", "固定返回：需要补液"),
    ("sufficient", "固定返回：不需要补液"),
])
def test_simulated_result_roundtrips_and_is_visible_in_tooltips(application, mode, label):
    kind = ActionType.VISION_MENISCUS
    dialog = ActionConfigDialog(
        kind, {"name": "检测", "parameters": {"simulate_detection": True}},
        allow_node_output=True, node_output=NodeOutput("decision", "/result"),
    )
    choice = dialog.action_form._field_widgets["simulation_result"]
    assert choice.currentData() == "random"
    choice.setCurrentIndex(choice.findData(mode))
    assert choice.currentText() == label
    dialog._validate_and_accept()
    definition = dialog.get_action_definition()
    assert definition.parameters["simulation_result"] == mode
    assert dialog.get_node_output() == NodeOutput("decision", "/result")
    restored = ActionConfigDialog(kind, definition.to_dict())
    restored_choice = restored.action_form._field_widgets["simulation_result"]
    assert not restored_choice.isHidden() and restored_choice.currentText() == label
    tree = ActionCategoryTree()
    tree.render_actions([definition])
    assert tree.reveal_action(definition.id)
    assert label in tree.currentItem().toolTip(0)
    card = WorkflowNodeItem("n", SequenceItem("n", definition))
    assert label in card.toolTip()
    for widget in (dialog, restored, tree, card):
        widget.deleteLater()


def test_simulated_meniscus_is_identifiable_without_renaming_the_action(application):
    tree = ActionCategoryTree()
    for simulated in (True, False):
        action = ActionDefinition(
            "meniscus",
            "液面",
            ActionType.VISION_MENISCUS,
            {"camera_name": "right", "simulate_detection": simulated},
        )
        tree.render_actions([action])
        assert tree.reveal_action(action.id)
        assert ("模拟" in tree.currentItem().text(0)) is simulated
        selected = tree.selected_action()
        assert selected.name == "液面"
        card = WorkflowNodeItem("n", SequenceItem("n", selected))
        assert ("模拟" in card.toolTip()) is simulated
        card.deleteLater()
    tree.deleteLater()


def test_node_export_is_separate_from_action_definition(application):
    dialog = ActionConfigDialog(
        ActionType.VISION_RELOCALIZE,
        {
            "name": "检测",
            "parameters": {"action_mode": "teach", "station_name": "test", "arm": "left"},
        },
        allow_node_output=True,
    )
    dialog.output_editor.enabled.setChecked(True)
    dialog.output_editor.name.setText("tube")
    dialog.output_editor.field.setEditText("/height")
    dialog._validate_and_accept()
    assert dialog.result()
    assert dialog.get_node_output() == NodeOutput("tube", "/height")
    assert "output" not in dialog.get_action_definition().to_dict()
    dialog.close()
    dialog.deleteLater()


def test_canvas_output_edit_undo_and_redo(application):
    definition = ActionDefinition(
        "vision",
        "检测",
        ActionType.VISION_RELOCALIZE,
        {
            "action_mode": "teach",
            "arm": "left",
            "station_name": "test",
        },
    )
    canvas = WorkflowCanvasWidget()
    canvas.render_entries((SequenceItem("node", definition),))
    canvas.set_current_entry_row(0)
    binding = NodeOutput("tube", "/height")
    assert canvas.update_current_action(definition, output=binding, update_output=True)
    assert canvas.current_scope_entries()[0].output == binding
    canvas.undo()
    assert canvas.current_scope_entries()[0].output is None
    canvas.redo()
    assert canvas.current_scope_entries()[0].output == binding
    assert (
        canvas.document(workflow_id="test", name="test", revision=0).to_entries()[0].output
        == binding
    )
    canvas.close()
    canvas.deleteLater()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_output_form_has_no_overlaps_in_both_themes(application, theme):
    original = application.palette()
    original_style = application.styleSheet()
    original_font = application.font()
    font_path = Path("C:/Windows/Fonts/msyh.ttc")
    if font_path.is_file():
        QFontDatabase.addApplicationFont(str(font_path))
        application.setFont(QFont("Microsoft YaHei", 10))
    colors = LIGHT_COLORS if theme == "light" else DARK_COLORS
    application.setPalette(build_palette(colors))
    application.setStyleSheet(build_stylesheet(colors))
    dialog = ActionConfigDialog(
        ActionType.VISION_RELOCALIZE,
        {
            "name": "检测液面",
            "parameters": {"action_mode": "teach", "station_name": "test", "arm": "left"},
        },
        allow_node_output=True,
        node_output=NodeOutput("tube_liquid_level", "/height", "all"),
    )
    try:
        dialog.show()
        application.processEvents()
        dialog._adjust_to_content()
        application.processEvents()
        editor = dialog.output_editor
        assert editor.width() >= 300
        previous = -1
        for widget in (editor.name, editor.field, editor.mode, editor.required):
            geometry = widget.geometry()
            assert geometry.top() > previous
            assert geometry.width() >= widget.minimumSizeHint().width()
            previous = geometry.bottom()
        directory = Path("tmp/workflow-output-preview")
        directory.mkdir(parents=True, exist_ok=True)
        assert dialog.grab().save(str(directory / f"node-output-{theme}.png"))
    finally:
        dialog.close()
        dialog.deleteLater()
        application.setPalette(original)
        application.setStyleSheet(original_style)
        application.setFont(original_font)
