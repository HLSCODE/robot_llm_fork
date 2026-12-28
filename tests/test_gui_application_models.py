from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QThread, QTimer, Qt
from PySide6.QtTest import QTest
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QPushButton,
    QSizePolicy,
)

from src.application import (
    CompositionService,
    WorkflowEditingSession,
)
from src.domain.action_schema import get_action_schema
from src.domain.models import ActionDefinition, ActionType, SequenceItem
from src.domain.workflow import WorkflowDocument
from src.persistence.storage import JsonCompositionRepository
from src.devices.runtime.ids import BODY_AXIS, PIPETTE, RELAY_BANK, ROBOT_SYSTEM
from src.execution import ExecutionEvent, ExecutionEventType, ExecutionState
from src.gui.bridges.execution import ExecutionBridge
from src.gui.views.dialogs import (
    ActionConfigDialog,
    CompensationEditor,
    ContentSizedStackedWidget,
    PoseEditor,
    SchemaActionForm,
)
from src.gui.bridges.notifications import (
    GuiNotification,
    GuiNotificationCenter,
    GuiNotificationLevel,
)
from src.gui.view_models import DeviceViewModel, ExecutionViewModel
from src.gui.views.log_widget import LogFilter, LogWidget
from src.gui.controllers.startup import (
    GuiAuxiliaryServiceStartupWorker,
    GuiAuxiliaryStartupResultReceiver,
)


def _process_events_until(predicate, timeout_seconds: float = 2.0) -> bool:
    deadline = monotonic() + timeout_seconds
    while monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        sleep(0.005)
    QApplication.processEvents()
    return bool(predicate())


def _action(action_id: str) -> ActionDefinition:
    return ActionDefinition(
        id=action_id,
        name=f"Action {action_id}",
        type=ActionType.WAIT,
        parameters={"wait_seconds": 1.0},
    )


class WorkflowEditingSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = TemporaryDirectory()
        root = Path(self._temporary_directory.name)
        self.composition = CompositionService(
            JsonCompositionRepository(
                actions_directory=root / "actions",
                workflows_directory=root / "workflows",
                workflow_drafts_directory=root / "drafts",
            )
        )
        self.composition.save_task(
            "task-a",
            (SequenceItem.from_definition(_action("task-step")),),
            origin="test",
        )
        self.session = WorkflowEditingSession(self.composition)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_saved_workflow_is_instantiated_with_fresh_identity(self) -> None:
        first = self.session.instantiate("task-a")
        second = self.session.instantiate("task-a")

        self.assertNotEqual(first.uuid, second.uuid)
        self.assertNotEqual(first.items[0].uuid, second.items[0].uuid)
        self.assertEqual("task-step", first.items[0].definition.id)
        self.assertTrue(first.source_workflow_id)

    def test_missing_workflow_is_rejected(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.session.instantiate("missing")

    def test_save_as_same_name_overwrites_and_preserves_workflow_identity(self) -> None:
        original = self.composition.load_workflow("task-a")
        self.session.open("task-a")
        self.session.replace_document(
            WorkflowDocument.from_entries(
                workflow_id=original.workflow_id,
                name=original.name,
                revision=original.revision,
                entries=(SequenceItem.from_definition(_action("replacement")),),
            )
        )

        stored_name, state = self.session.save_as("task-a.workflow.json")

        stored = self.composition.load_workflow("task-a")
        self.assertEqual("task-a.workflow.json", stored_name)
        self.assertEqual(original.workflow_id, stored.workflow_id)
        self.assertEqual(original.revision + 1, stored.revision)
        self.assertEqual("replacement", stored.to_entries()[0].definition.id)
        self.assertEqual(stored_name, state.workflow_name)
        self.assertFalse(state.dirty)

    def test_save_as_new_name_keeps_original_and_rebinds_editor(self) -> None:
        original = self.composition.load_workflow("task-a")
        self.session.open("task-a")

        stored_name, state = self.session.save_as("task-b.workflow.json")

        saved = self.composition.load_workflow("task-b")
        self.assertEqual("task-b.workflow.json", stored_name)
        self.assertNotEqual(original.workflow_id, saved.workflow_id)
        self.assertEqual(original.to_dict(), self.composition.load_workflow("task-a").to_dict())
        self.assertEqual(stored_name, state.workflow_name)

    def test_save_as_existing_other_name_overwrites_that_target_only(self) -> None:
        self.composition.save_task(
            "task-b",
            (SequenceItem.from_definition(_action("old-b")),),
            origin="test",
        )
        target_before = self.composition.load_workflow("task-b")
        source_before = self.composition.load_workflow("task-a")
        self.session.open("task-a")

        _, state = self.session.save_as("task-b.workflow.json")

        target_after = self.composition.load_workflow("task-b")
        self.assertEqual(target_before.workflow_id, target_after.workflow_id)
        self.assertEqual("task-step", target_after.to_entries()[0].definition.id)
        self.assertEqual(source_before.to_dict(), self.composition.load_workflow("task-a").to_dict())
        self.assertEqual("task-b.workflow.json", state.workflow_name)


class DeviceAndExecutionViewModelTests(unittest.TestCase):
    def test_device_state_is_derived_from_service_snapshot(self) -> None:
        statuses = {
            ROBOT_SYSTEM: {"ready": True},
            BODY_AXIS: {"ready": False},
            PIPETTE: {"ready": True},
            RELAY_BANK: {"ready": True},
        }
        devices = SimpleNamespace(status=lambda: statuses)

        state = DeviceViewModel(devices).snapshot()

        self.assertTrue(state.robot_ready)
        self.assertFalse(state.body_ready)
        self.assertFalse(hasattr(state, 'pipette_ready'))
        self.assertTrue(state.relay_ready)

    def test_execution_controls_follow_runtime_state_machine(self) -> None:
        execution = _FakeExecutionService()
        view_model = ExecutionViewModel(execution)

        self.assertFalse(view_model.snapshot().active)
        execution.state = ExecutionState.RUNNING
        paused = view_model.toggle_pause()
        self.assertEqual(ExecutionState.PAUSED, paused.state)
        self.assertEqual("继续", paused.pause_button_text)
        resumed = view_model.toggle_pause()
        self.assertEqual(ExecutionState.RUNNING, resumed.state)
        cancelled = view_model.cancel()
        self.assertEqual(ExecutionState.CANCELLING, cancelled.state)

    def test_pause_button_never_chooses_between_multiple_remote_runs(self) -> None:
        execution = _FakeExecutionService()
        execution.active_run_ids = ("left", "right")
        view_model = ExecutionViewModel(execution)
        for state in (ExecutionState.RUNNING, ExecutionState.PAUSED):
            execution.state = state
            view = view_model.toggle_pause()
            self.assertFalse(view.can_pause or view.can_resume)
            self.assertTrue(view.can_cancel)
            self.assertEqual(state, execution.state)


class SchemaActionFormTests(unittest.TestCase):
    def test_rack_field_displays_alias_but_roundtrips_id(self):
        params = {"目标": "阵列孔位", "rack": "right_rack", "direction": "取管", "stage": "预留"}
        form = SchemaActionForm(ActionType.MOVE, params, rack_choices_reader=lambda: [
            ("left_rack", "接收架（左臂）"), ("right_rack", "出料架（右臂）")])
        combo = form._field_widgets["rack"]
        self.assertIsInstance(combo, QComboBox)
        self.assertEqual(combo.currentText(), "出料架（右臂）")
        self.assertEqual(form.parameters()["rack"], "right_rack")
        combo.setCurrentIndex(combo.findData("left_rack"))
        self.assertEqual(form.parameters()["rack"], "left_rack")
        form.deleteLater()

        form = SchemaActionForm(ActionType.MOVE, params, rack_choices_reader=lambda: [("other", "其他")])
        combo = form._field_widgets["rack"]
        self.assertEqual(combo.currentData(), "")
        self.assertIn("right_rack", combo.currentText())
        self.assertTrue(form.mark_missing_required_fields())
        form.deleteLater()

    def test_motion_mode_popup_keeps_sender_alive_until_event_returns(self) -> None:
        form = SchemaActionForm(
            ActionType.MOVE,
            {"目标": "机械臂", "臂": "左", "模式": "move_j", "点位": [0] * 6},
            robot_provider="tianji",
        )
        form.show()
        QApplication.processEvents()
        try:
            for selected_mode in ("move_joints", "move_l", "move_joints"):
                mode = form._field_widgets["模式"]
                self.assertIsInstance(mode, QComboBox)
                signal_observations = []
                mode.currentIndexChanged.connect(
                    lambda _index, sender=mode: signal_observations.append(isValid(sender))
                )
                mode.showPopup()
                QApplication.processEvents()
                index = mode.model().index(mode.findData(selected_mode), 0)
                view = mode.view()
                QTest.mouseClick(
                    view.viewport(),
                    Qt.MouseButton.LeftButton,
                    pos=view.visualRect(index).center(),
                )
                self.assertEqual([True], signal_observations)
                self.assertEqual(selected_mode, form._field_widgets["模式"].currentData())
                self.assertEqual(selected_mode == "move_joints", "关节角" in form.field_names)
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertFalse(isValid(mode))
        finally:
            form.close()
            form.deleteLater()

    def test_tianji_joint_mode_capture_and_switching_preserve_separate_targets(self) -> None:
        requested: list[str] = []

        def read_joints(arm: str) -> list[float]:
            requested.append(arm)
            return [1, 2, 3, 4, 5, 6, 7]

        form = SchemaActionForm(
            ActionType.MOVE, {"目标": "机械臂", "臂": "右", "模式": "move_joints"},
            robot_provider="tianji", joints_reader=read_joints,
        )
        self.assertIn("关节角", form.field_names)
        self.assertNotIn("点位", form.field_names)
        self.assertNotIn("补偿", form.field_names)
        editor = form.findChild(PoseEditor)
        assert editor is not None
        editor.read_button.click()
        self.assertTrue(_process_events_until(lambda: editor.read_button.isEnabled()))
        self.assertEqual(["右"], requested)
        self.assertEqual([1, 2, 3, 4, 5, 6, 7], form.parameters()["关节角"])
        mode = form._field_widgets["模式"]
        assert isinstance(mode, QComboBox)
        self.assertGreaterEqual(mode.findData("move_j"), 0)
        mode.setCurrentIndex(mode.findData("move_l"))
        self.assertIn("点位", form.field_names)
        self.assertIn("补偿", form.field_names)
        mode = form._field_widgets["模式"]
        assert isinstance(mode, QComboBox)
        mode.setCurrentIndex(mode.findData("move_joints"))
        self.assertEqual([1, 2, 3, 4, 5, 6, 7], form.parameters()["关节角"])
        self.assertNotIn("点位", form.parameters())
        form.deleteLater()

    def test_both_providers_preserve_cartesian_move_j(self) -> None:
        parameters = {"目标": "机械臂", "臂": "左", "模式": "move_j", "点位": [0] * 6}
        realman = SchemaActionForm(ActionType.MOVE, parameters, robot_provider="realman")
        self.assertEqual("move_j", realman.parameters()["模式"])
        self.assertEqual([0] * 6, realman.parameters()["点位"])
        tianji = SchemaActionForm(ActionType.MOVE, parameters, robot_provider="tianji")
        self.assertEqual("move_j", tianji.parameters()["模式"])
        self.assertEqual([0] * 6, tianji.parameters()["点位"])
        self.assertNotIn("关节角", tianji.parameters())
        realman.deleteLater()
        tianji.deleteLater()

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_every_action_and_variant_uses_canonical_field_names(self) -> None:
        schema = get_action_schema()
        for action_type in ActionType:
            type_schema = schema[action_type.value]
            variants = type_schema.get("variants")
            if variants is None:
                form = SchemaActionForm(action_type)
                self.assertEqual(
                    set(type_schema.get("fields", {})),
                    set(form.field_names),
                )
                form.deleteLater()
                continue
            variant_key = type_schema["variant_key"]
            for variant_name, variant_schema in variants.items():
                form = SchemaActionForm(
                    action_type,
                    {variant_key: variant_name},
                )
                self.assertEqual(set(variants), set(form.variant_names))
                visible_fields = {
                    field_name
                    for field_name, field_schema in variant_schema["fields"].items()
                    if field_name != variant_key and not field_schema.get("hidden", False)
                }
                self.assertEqual(
                    visible_fields,
                    set(form.field_names),
                )
                self.assertEqual(
                    variant_name,
                    form.parameters()[variant_key],
                )
                form.deleteLater()

    def test_visual_capture_restores_editable_labeled_parameters(self) -> None:
        form = SchemaActionForm(ActionType.VISION_CAPTURE)
        robot = form._field_widgets["目标机械臂"]
        workflow = form._field_widgets["工作流"]
        debug_images = form._field_widgets["调试图片"]
        assert isinstance(robot, QComboBox)
        assert isinstance(workflow, QComboBox)
        assert isinstance(debug_images, QCheckBox)

        self.assertTrue(robot.isEnabled())
        self.assertEqual("左臂 (Robot1)", robot.currentText())
        robot.setCurrentIndex(robot.findData("robot2"))
        workflow.setCurrentIndex(workflow.findData("vertical"))
        debug_images.setChecked(False)

        parameters = form.parameters()
        self.assertEqual("robot2", parameters["目标机械臂"])
        self.assertEqual("vertical", parameters["工作流"])
        self.assertFalse(parameters["调试图片"])
        form.deleteLater()

    def test_visual_relocalization_switches_localized_mode_fields(self) -> None:
        requested_arms: list[str | None] = []
        requested_camera_arms: list[str | None] = []

        def station_choices(arm: str | None) -> list[tuple[str, str]]:
            requested_arms.append(arm)
            if arm == "right":
                return [("station-right", "右臂工位")]
            return [("station-left", "左臂工位")]

        def camera_choices(arm: str | None) -> list[tuple[str, str]]:
            requested_camera_arms.append(arm)
            if arm == "right":
                return [("monitor2", "右侧深度相机 (monitor2)")]
            return [("monitor1", "左侧深度相机 (monitor1)")]

        form = SchemaActionForm(
            ActionType.VISION_RELOCALIZE,
            {
                "action_mode": "run",
                "arm": "left",
                "station_id": "station-left",
            },
            station_choices_reader=station_choices,
            camera_choices_reader=camera_choices,
        )
        mode = form._variant_combo
        arm = form._field_widgets["arm"]
        station = form._field_widgets["station_id"]
        move_mode = form._field_widgets["move_mode"]
        assert mode is not None
        assert isinstance(arm, QComboBox)
        assert isinstance(station, QComboBox)
        assert isinstance(move_mode, QComboBox)

        self.assertEqual("运行时重定位", mode.currentText())
        self.assertEqual("左臂", arm.currentText())
        self.assertEqual("左臂工位", station.currentText())
        self.assertEqual("关节运动 (move_j)", move_mode.currentText())
        self.assertEqual(
            {"arm", "station_id", "move_mode"},
            set(form.field_names),
        )

        arm.setCurrentIndex(arm.findData("right"))
        self.assertEqual("right", requested_arms[-1])
        self.assertEqual("右臂工位", station.itemText(1))
        station.setCurrentIndex(station.findData("station-right"))

        mode.setCurrentIndex(mode.findData("teach"))
        QApplication.processEvents()
        arm = form._field_widgets["arm"]
        assert isinstance(arm, QComboBox)
        self.assertEqual(
            {
                "arm",
                "station_name",
                "photo_pose",
                "camera_name",
                "marker_width",
                "marker_height",
                "move_mode",
            },
            set(form.field_names),
        )
        self.assertEqual("teach", form.parameters()["action_mode"])
        self.assertNotIn("station_id", form.field_names)
        camera = form._field_widgets["camera_name"]
        assert isinstance(camera, QComboBox)
        self.assertEqual("跟随所选机械臂默认相机", camera.itemText(0))
        self.assertEqual("", camera.itemData(0))
        self.assertEqual("right", requested_camera_arms[-1])
        self.assertEqual(2, camera.count())
        self.assertEqual("右侧深度相机 (monitor2)", camera.itemText(1))
        camera.setCurrentIndex(camera.findData("monitor2"))
        self.assertEqual("monitor2", form.parameters()["camera_name"])

        arm.setCurrentIndex(arm.findData("left"))
        self.assertEqual("left", requested_camera_arms[-1])
        self.assertEqual(-1, camera.findData("monitor2"))
        self.assertGreaterEqual(camera.findData("monitor1"), 0)
        arm.setCurrentIndex(arm.findData("right"))

        mode.setCurrentIndex(mode.findData("run"))
        QApplication.processEvents()
        self.assertEqual("station-right", form.parameters()["station_id"])
        form.deleteLater()

    def test_visual_relocalization_drops_camera_outside_current_arm_choices(self) -> None:
        form = SchemaActionForm(
            ActionType.VISION_RELOCALIZE,
            {
                "action_mode": "teach",
                "arm": "left",
                "station_name": "左臂工位",
                "camera_name": "right-camera",
            },
            camera_choices_reader=lambda arm: (
                [("left-camera", "左臂相机")] if arm == "left" else []
            ),
        )

        camera = form._field_widgets["camera_name"]
        assert isinstance(camera, QComboBox)
        self.assertEqual(-1, camera.findData("right-camera"))
        self.assertEqual("", camera.currentData())
        self.assertNotIn("camera_name", form.parameters())
        form.deleteLater()

    def test_move_compensation_uses_guided_editor_and_reads_udp_snapshot(self) -> None:
        calls: list[dict[str, float]] = []

        def read_localization(**options: float) -> dict[str, float]:
            calls.append(options)
            return {
                "id": 7,
                "x": 1.25,
                "y": -2.5,
                "angle": 30.0,
                "timestamp": 10.0,
            }

        form = SchemaActionForm(
            ActionType.MOVE,
            {
                "目标": "机械臂",
                "臂": "左",
                "模式": "move_j",
                "点位": [0, 0, 0, 0, 0, 0],
            },
            localization_reader=read_localization,
        )
        editor = form.findChild(CompensationEditor, "compensationEditor")
        assert editor is not None
        editor.mode_combo.setCurrentIndex(editor.mode_combo.findData("udp"))
        button = editor.findChild(QPushButton, "captureLocalizationButton")
        assert button is not None
        button.click()

        compensation = form.parameters()["补偿"]

        self.assertEqual([{"max_age": 2.0, "wait_timeout": 0.0}], calls)
        self.assertEqual("udp", compensation["mode"])
        self.assertEqual(1.25, compensation["udp"]["teach_offset"]["x"])
        form.deleteLater()

    def test_visual_compensation_loads_stations_for_selected_arm(self) -> None:
        requested_arms: list[str | None] = []

        def station_choices(arm: str | None) -> list[tuple[str, str]]:
            requested_arms.append(arm)
            return [("station-a", "装粉工位（左臂）")]

        form = SchemaActionForm(
            ActionType.MOVE,
            {
                "目标": "机械臂",
                "臂": "左",
                "模式": "move_j",
                "点位": [0, 0, 0, 0, 0, 0],
                "补偿": {
                    "mode": "vision",
                    "vision": {"station_id": "station-a", "arm": "left"},
                },
            },
            station_choices_reader=station_choices,
        )
        editor = form.findChild(CompensationEditor, "compensationEditor")
        assert editor is not None

        compensation = form.parameters()["补偿"]

        self.assertIn("left", requested_arms)
        self.assertEqual(
            {
                "mode": "vision",
                "vision": {"station_id": "station-a", "arm": "left"},
            },
            compensation,
        )
        form.deleteLater()

    def test_compensation_stack_sizes_itself_from_the_visible_page(self) -> None:
        form = SchemaActionForm(ActionType.MOVE, {"目标": "机械臂"})
        editor = form.findChild(CompensationEditor, "compensationEditor")
        assert editor is not None
        stack = editor.findChild(ContentSizedStackedWidget, "compensationPages")
        assert stack is not None

        for mode in ("none", "udp", "vision"):
            editor.mode_combo.setCurrentIndex(editor.mode_combo.findData(mode))
            QApplication.processEvents()
            current = stack.currentWidget()
            assert current is not None
            self.assertEqual(current.sizeHint(), stack.sizeHint())
            self.assertEqual(
                QSizePolicy.Policy.Fixed,
                stack.sizePolicy().verticalPolicy(),
            )
        form.deleteLater()

    def test_pose_editor_reads_the_selected_arm_without_blocking_the_form(self) -> None:
        requested_arms: list[str] = []

        def read_pose(arm: str) -> list[float]:
            requested_arms.append(arm)
            return [0.1, -0.2, 0.3, 1.0, -1.1, 1.2]

        form = SchemaActionForm(
            ActionType.MOVE,
            {"目标": "机械臂", "臂": "右"},
            pose_reader=read_pose,
        )
        editor = form.findChild(PoseEditor, "poseEditor")
        assert editor is not None

        editor.read_button.click()
        self.assertTrue(
            _process_events_until(lambda: editor.read_button.isEnabled())
        )

        self.assertEqual(["右"], requested_arms)
        self.assertEqual(
            [0.1, -0.2, 0.3, 1.0, -1.1, 1.2],
            form.parameters()["点位"],
        )
        form.deleteLater()

    def test_live_pose_buttons_follow_schema_arm_sources(self) -> None:
        requested_arms: list[str] = []

        def read_pose(arm: str) -> list[float]:
            requested_arms.append(arm)
            return [0.11, -0.22, 0.33, 1.1, -1.2, 1.3]

        circle_form = SchemaActionForm(
            ActionType.MANIPULATE,
            {"执行器": "右臂转圈注液"},
            pose_reader=read_pose,
        )
        circle_editor = circle_form._field_widgets["位姿"]
        assert isinstance(circle_editor, PoseEditor)
        circle_editor.read_button.click()
        self.assertTrue(
            _process_events_until(lambda: circle_editor.read_button.isEnabled())
        )
        self.assertEqual(["right"], requested_arms)
        self.assertEqual(
            "[0.11, -0.22, 0.33, 1.1, -1.2, 1.3]",
            circle_form.parameters()["位姿"],
        )
        circle_form.deleteLater()

        teach_form = SchemaActionForm(
            ActionType.VISION_RELOCALIZE,
            {
                "action_mode": "teach",
                "arm": "right",
                "station_name": "右臂工位",
            },
            pose_reader=read_pose,
        )
        photo_editor = teach_form._field_widgets["photo_pose"]
        assert isinstance(photo_editor, PoseEditor)
        photo_editor.read_button.click()
        self.assertTrue(
            _process_events_until(lambda: photo_editor.read_button.isEnabled())
        )
        self.assertEqual(["right", "right"], requested_arms)

        photo_editor.input.clear()
        arm = teach_form._field_widgets["arm"]
        assert isinstance(arm, QComboBox)
        arm.setCurrentIndex(arm.findData("left"))
        photo_editor.read_button.click()
        self.assertTrue(
            _process_events_until(lambda: photo_editor.read_button.isEnabled())
        )
        self.assertEqual(["right", "right", "left"], requested_arms)
        teach_form.deleteLater()

    def test_optional_live_pose_is_omitted_when_left_empty(self) -> None:
        form = SchemaActionForm(
            ActionType.VISION_RELOCALIZE,
            {
                "action_mode": "teach",
                "arm": "left",
                "station_name": "左臂工位",
            },
        )

        parameters = form.parameters()

        self.assertNotIn("photo_pose", parameters)
        self.assertNotIn("camera_name", parameters)
        form.deleteLater()

    def test_required_fields_use_red_indicators_and_error_borders(self) -> None:
        dialog = ActionConfigDialog(ActionType.MOVE)
        indicators = dialog.findChildren(QLabel, "requiredFieldIndicator")

        with patch("src.gui.views.dialogs.show_warning") as warning:
            dialog._validate_and_accept()

        pose_editor = dialog.findChild(PoseEditor, "poseEditor")
        assert pose_editor is not None
        self.assertEqual(2, len(indicators))
        self.assertTrue(all(label.property("themeRole") == "danger" for label in indicators))
        self.assertEqual("error", dialog.name_input.property("validationState"))
        self.assertEqual("error", pose_editor.input.property("validationState"))
        warning.assert_called_once()

        dialog.name_input.setText("move-current-pose")
        pose_editor.input.setText("[0, 0, 0, 0, 0, 0]")
        self.assertEqual("", dialog.name_input.property("validationState"))
        self.assertEqual("", pose_editor.input.property("validationState"))
        dialog.deleteLater()

    def test_invalid_required_pose_keeps_its_error_border(self) -> None:
        form = SchemaActionForm(
            ActionType.MOVE,
            {"目标": "机械臂", "点位": [0, 0, 0, 0, 0, 0]},
        )
        editor = form.findChild(PoseEditor, "poseEditor")
        assert editor is not None
        editor.input.setText("not-json")

        with self.assertRaisesRegex(ValueError, "JSON 数组"):
            form.parameters()

        self.assertEqual("error", editor.input.property("validationState"))
        form.deleteLater()

    def test_action_dialog_shrinks_after_switching_to_a_shorter_variant(self) -> None:
        dialog = ActionConfigDialog(
            ActionType.MANIPULATE,
            {"parameters": {"执行器": "智能加粉"}},
        )
        dialog.show()
        QApplication.processEvents()
        tall_height = dialog.height()
        variant_combo = dialog.action_form.findChild(QComboBox)
        assert variant_combo is not None

        variant_combo.setCurrentIndex(variant_combo.findData("快换手"))
        self.assertTrue(
            _process_events_until(
                lambda: dialog.height() < tall_height,
            )
        )

        self.assertLess(dialog.height(), tall_height)
        self.assertLessEqual(dialog.height(), dialog.sizeHint().height() + 2)
        self.assertEqual(
            QSizePolicy.Policy.Fixed,
            dialog.action_form.sizePolicy().verticalPolicy(),
        )
        dialog.close()

    def test_action_dialog_preserves_robot_profile_when_editing(self) -> None:
        dialog = ActionConfigDialog(
            ActionType.WAIT,
            {
                "id": "wait",
                "name": "wait",
                "parameters": {"wait_seconds": 1.0},
                "robot_profile_id": "tianji-tianji-dual",
            },
        )

        dialog._validate_and_accept()

        self.assertEqual(
            "tianji-tianji-dual",
            dialog.get_action_definition().robot_profile_id,
        )
        dialog.close()

    def test_preselected_move_target_is_locked_without_a_duplicate_selector(self) -> None:
        dialog = ActionConfigDialog(
            ActionType.MOVE,
            initial_variant="身体移动",
        )

        self.assertIsNone(dialog.action_form._variant_combo)
        self.assertEqual(("身体",), dialog.action_form.variant_names)
        self.assertEqual("身体", dialog.action_form.parameters()["目标"])
        self.assertEqual(("位置",), dialog.action_form.field_names)
        dialog.deleteLater()

    def test_relative_arm_move_can_be_preselected_directly(self) -> None:
        dialog = ActionConfigDialog(
            ActionType.MOVE,
            initial_variant="机械臂相对移动",
        )

        self.assertEqual("机械臂相对", dialog.action_form.parameters()["目标"])
        self.assertIn("x_mm", dialog.action_form.field_names)
        dialog.deleteLater()


class GuiNotificationCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_notifications_separate_modal_and_non_modal_presentation_paths(self) -> None:
        parent = SchemaActionForm(ActionType.WAIT)
        logs: list[GuiNotification] = []
        toasts: list[GuiNotification] = []
        presenter = _FakeNotificationPresenter()
        notifications = GuiNotificationCenter(
            parent,
            log_sink=logs.append,
            toast_sink=toasts.append,
            presenter=presenter,
            history_limit=2,
        )

        notifications.info("ready")
        warning = notifications.warning("device unavailable")
        notifications.error("execution failed", modal=False)

        state = notifications.snapshot()
        self.assertEqual(
            ["device unavailable", "execution failed"],
            [item.message for item in state.history],
        )
        self.assertEqual(GuiNotificationLevel.ERROR, state.latest.level)
        self.assertEqual(
            ["ready", "device unavailable", "execution failed"],
            [notification.message for notification in logs],
        )
        self.assertEqual([warning], presenter.shown)
        self.assertEqual([logs[-1]], toasts)
        presenter.confirmed = True
        self.assertTrue(notifications.confirm("continue?"))
        parent.deleteLater()

    def test_log_widget_counts_filters_and_clears_typed_notifications(self) -> None:
        log_widget = LogWidget()
        counts: list[tuple[int, int]] = []
        log_widget.counts_changed.connect(
            lambda errors, warnings: counts.append((errors, warnings))
        )
        notifications = (
            GuiNotification(GuiNotificationLevel.INFO, "提示", "ready"),
            GuiNotification(GuiNotificationLevel.WARNING, "警告", "low pressure"),
            GuiNotification(GuiNotificationLevel.ERROR, "错误", "motion failed"),
            GuiNotification(GuiNotificationLevel.CRITICAL, "严重", "emergency"),
        )
        for notification in notifications:
            log_widget.append_notification(notification)

        self.assertEqual(2, log_widget.error_count)
        self.assertEqual(1, log_widget.warning_count)
        self.assertEqual((2, 1), counts[-1])
        self.assertIn("ready", log_widget.toPlainText())

        log_widget.set_filter(LogFilter.ERRORS)
        self.assertIn("motion failed", log_widget.toPlainText())
        self.assertIn("emergency", log_widget.toPlainText())
        self.assertNotIn("low pressure", log_widget.toPlainText())

        log_widget.set_filter(LogFilter.WARNINGS)
        self.assertEqual(1, len(log_widget.toPlainText().splitlines()))
        self.assertIn("low pressure", log_widget.toPlainText())

        log_widget.clear()
        self.assertEqual("", log_widget.toPlainText())
        self.assertEqual((0, 0), counts[-1])
        log_widget.deleteLater()


    def test_worker_notification_is_presented_on_gui_thread(self) -> None:
        parent = SchemaActionForm(ActionType.WAIT)
        sink_threads: list[QThread] = []
        notifications = GuiNotificationCenter(
            parent,
            log_sink=lambda _message: sink_threads.append(QThread.currentThread()),
            toast_sink=lambda _notification: None,
            presenter=_FakeNotificationPresenter(),
        )
        gui_thread = QThread.currentThread()
        worker = Thread(target=lambda: notifications.info("background event"))

        worker.start()
        worker.join()
        QApplication.processEvents()

        self.assertEqual([gui_thread], sink_threads)
        parent.deleteLater()


class ExecutionBridgeTests(unittest.TestCase):
    def test_parallel_branch_event_preserves_runtime_identity_and_state(self) -> None:
        bridge = ExecutionBridge(SimpleNamespace(
            execution=object(),
            safety=object(),
        ))
        emitted: list[tuple[str, str, str, str]] = []
        bridge.parallel_branch_state.connect(
            lambda parallel_id, branch_id, state, message: emitted.append(
                (parallel_id, branch_id, state, message)
            )
        )

        bridge._on_event(ExecutionEvent(  # noqa: SLF001
            run_id="run-1",
            event_type=ExecutionEventType.PARALLEL_BRANCH_FAILED,
            origin="test",
            message="branch failed",
            data={
                "parallel_id": "parallel-1",
                "branch_id": "branch-2",
                "branch_state": "failed",
            },
        ))

        self.assertEqual(
            [("parallel-1", "branch-2", "failed", "branch failed")],
            emitted,
        )
        bridge.deleteLater()


class GuiAuxiliaryStartupResultReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_worker_result_schedules_transition_on_gui_thread(self) -> None:
        transition_completed = Event()
        thread_finished = Event()
        callback_threads: list[QThread] = []
        worker_thread = QThread()
        worker = GuiAuxiliaryServiceStartupWorker(lambda: ("ready",))

        def handle_completed(_snapshots: object) -> None:
            callback_threads.append(QThread.currentThread())
            QTimer.singleShot(0, transition_completed.set)

        receiver = GuiAuxiliaryStartupResultReceiver(
            handle_completed,
            self.fail,
            thread_finished.set,
        )
        worker.moveToThread(worker_thread)
        worker_thread.started.connect(worker.run)
        worker.completed.connect(
            receiver.handle_completed,
            Qt.ConnectionType.QueuedConnection,
        )
        worker.completed.connect(
            worker_thread.quit,
            Qt.ConnectionType.DirectConnection,
        )
        worker_thread.finished.connect(
            receiver.handle_thread_finished,
            Qt.ConnectionType.QueuedConnection,
        )

        worker_thread.start()

        self.assertTrue(_process_events_until(transition_completed.is_set))
        self.assertTrue(_process_events_until(thread_finished.is_set))
        self.assertEqual([QThread.currentThread()], callback_threads)
        self.assertTrue(worker_thread.wait(1000))
        worker.deleteLater()
        receiver.deleteLater()
        worker_thread.deleteLater()


class _FakeExecutionService:
    def __init__(self) -> None:
        self.state = ExecutionState.IDLE
        self.active_run_ids: tuple[str, ...] = ()

    def snapshot(self):
        return SimpleNamespace(
            active_run_ids=self.active_run_ids,
            state=self.state,
            active=self.state in {
                ExecutionState.STARTING,
                ExecutionState.RUNNING,
                ExecutionState.PAUSED,
                ExecutionState.CANCELLING,
            },
        )

    def pause(self) -> None:
        self.state = ExecutionState.PAUSED

    def resume(self) -> None:
        self.state = ExecutionState.RUNNING

    def cancel(self) -> None:
        self.state = ExecutionState.CANCELLING


class _FakeNotificationPresenter:
    def __init__(self) -> None:
        self.shown = []
        self.confirmed = False

    def show(self, _parent, notification) -> None:
        self.shown.append(notification)

    def confirm(self, _parent, _title: str, _message: str) -> bool:
        return self.confirmed


if __name__ == "__main__":
    unittest.main()
