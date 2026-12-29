from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
import unittest
from tool_support import tool_settings
from unittest.mock import patch

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QSizePolicy

from src.application import create_application_services
from src.application.camera_access import CameraStatus
from src.application.saved_tasks import TaskRequestContext
from src.domain.models import (
    ActionDefinition, ActionType, LoopBlock, ParallelBlock, ParallelBranch, SequenceItem,
)
from src.domain.workflow import WorkflowDocument
from src.configuration.settings import ApplicationSettings
from src.devices.runtime.ids import BODY_AXIS, CAMERA, RELAY_BANK, ROBOT_SYSTEM
from src.execution import ExecutionState
from src.gui import GuiStartupState, MainWindow
from src.gui.branding import APPLICATION_NAME
from src.gui.controllers.startup import GuiHardwareStartupWorker, GuiStartupLifecycle
from src.gui.theme import ThemeController, ThemeMode
from src.gui.shortcuts import DEFAULT_SHORTCUTS
from src.gui.views import StartupProgressCard
from src.gui.views.action_picker import ActionPickerDialog
from src.gui.views.ai_assistant import AIAssistantWidget
from src.gui.views.dialogs import ActionConfigDialog
from src.gui.views.log_widget import LogFilter
from src.gui.views.node_insertion import BlockCountDialog, InsertKind
from src.gui.views.workflow_canvas.items import InsertionItem
from src.gui.views.workflow_canvas.tokens import (
    LOOP_HEADER_HEIGHT,
    LOOP_SECTION_GAP,
    PARALLEL_BODY_TOP,
    PARALLEL_BRANCH_PADDING,
    PARALLEL_BRANCH_WIDTH,
    PARALLEL_CHILD_GAP,
    PARALLEL_CHILD_HEIGHT,
)


def _wait_until(predicate, *, timeout_seconds: float = 2.0) -> bool:
    deadline = monotonic() + timeout_seconds
    while monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        sleep(0.005)
    QApplication.processEvents()
    return bool(predicate())


def _dispose_window(window: MainWindow) -> None:
    window.close()
    QApplication.processEvents()
    window.shutdown_after_event_loop()
    # Without exec(), drain queued title bar refreshes before deleting the
    # window. Otherwise the next test's theme also repolishes old windows.
    QApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    window.deleteLater()
    QApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


class GuiStartupLifecycleTests(unittest.TestCase):
    def test_lifecycle_rejects_duplicate_and_out_of_order_transitions(self) -> None:
        lifecycle = GuiStartupLifecycle()

        self.assertTrue(lifecycle.begin())
        self.assertFalse(lifecycle.begin())
        self.assertTrue(lifecycle.begin_hardware_initialization())
        self.assertFalse(lifecycle.begin_hardware_initialization())
        lifecycle.mark_ready()
        self.assertEqual(GuiStartupState.READY, lifecycle.state)
        with self.assertRaisesRegex(RuntimeError, "requires initializing_hardware"):
            lifecycle.mark_ready()
        lifecycle.close()
        self.assertEqual(GuiStartupState.CLOSED, lifecycle.state)
        self.assertFalse(lifecycle.begin())

    def test_waiting_startup_can_fail_explicitly(self) -> None:
        lifecycle = GuiStartupLifecycle()

        lifecycle.begin()
        lifecycle.mark_failed()

        self.assertEqual(GuiStartupState.FAILED, lifecycle.state)
        self.assertFalse(lifecycle.begin_hardware_initialization())

    def test_hardware_startup_failure_records_device_and_traceback(self) -> None:
        def fail_initialization() -> None:
            raise RuntimeError("native initialization failed")

        with self.assertLogs(
            "src.gui.controllers.startup",
            level="ERROR",
        ) as captured:
            result = GuiHardwareStartupWorker._run_step(
                ROBOT_SYSTEM,
                fail_initialization,
            )

        self.assertFalse(result.succeeded)
        self.assertEqual("native initialization failed", result.error)
        message = "\n".join(captured.output)
        self.assertIn("device_id=robot-system", message)
        self.assertIn("RuntimeError: native initialization failed", message)

    def test_optional_camera_failure_does_not_fail_startup_probe(self) -> None:
        camera_access = unittest.mock.MagicMock()
        camera_access.probe_all.return_value = CameraStatus(
            available=True,
            camera_count=1,
            cameras=(
                {"name": "left", "required": True, "frame_received": True},
                {
                    "name": "head",
                    "required": False,
                    "frame_received": False,
                    "error": "未连接",
                },
            ),
        )
        services = unittest.mock.MagicMock()
        services.camera_access = camera_access
        worker = GuiHardwareStartupWorker(services, initialize_mobile_base=False)

        status = worker._probe_cameras()

        self.assertIs(status, camera_access.probe_all.return_value)

    def test_relay_failure_is_reported_and_camera_probe_still_runs(self) -> None:
        services = unittest.mock.MagicMock()
        services.simulation = False
        services.manual_control.initialize_pipette.return_value = True
        services.camera_access.probe_all.return_value = CameraStatus(
            available=True,
            camera_count=0,
            cameras=(),
        )

        def initialize(device_id: str) -> None:
            if device_id == RELAY_BANK:
                raise RuntimeError("relay serial open failed")

        services.devices.initialize.side_effect = initialize
        worker = GuiHardwareStartupWorker(services, initialize_mobile_base=False)
        completed: list[tuple] = []
        worker.completed.connect(completed.append)

        with self.assertLogs("src.gui.controllers.startup", level="ERROR") as captured:
            worker.run()

        relay_result = next(result for result in completed[0] if result.device_id == RELAY_BANK)
        self.assertFalse(relay_result.succeeded)
        self.assertEqual("relay serial open failed", relay_result.error)
        self.assertIn("device_id=relay-bank", "\n".join(captured.output))
        self.assertEqual(CAMERA, completed[0][-1].device_id)
        self.assertTrue(completed[0][-1].succeeded)
        services.camera_access.probe_all.assert_called_once()

    def test_required_camera_failure_fails_startup_probe(self) -> None:
        camera_access = unittest.mock.MagicMock()
        camera_access.probe_all.return_value = CameraStatus(
            available=False,
            camera_count=0,
            cameras=(
                {
                    "name": "right",
                    "required": True,
                    "frame_received": False,
                    "error": "启动失败",
                },
            ),
        )
        services = unittest.mock.MagicMock()
        services.camera_access = camera_access
        worker = GuiHardwareStartupWorker(services, initialize_mobile_base=False)

        with self.assertRaisesRegex(RuntimeError, "right: 启动失败"):
            worker._probe_cameras()


class GuiSimulationSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.services = create_application_services(
            tool_settings(),
            simulation=True,
        )
        startup_action = ActionDefinition(
            id="startup-task-action",
            name="启动任务动作",
            type=ActionType.WAIT,
            parameters={"wait_seconds": 1.0},
        )
        self.services.composition.save_task(
            "startup-visible",
            (SequenceItem.from_definition(startup_action),),
            origin="test",
        )
        self.window = MainWindow(
            self.services,
            ThemeController(self.application, ThemeMode.SYSTEM),
        )
        self.window.show()
        self.assertTrue(
            _wait_until(
                lambda: self.window.startup_state is GuiStartupState.READY
            )
        )

    def tearDown(self) -> None:
        if self.services.execution.snapshot().active:
            self.services.execution.cancel()
            self.services.execution.wait(timeout=1)
        self.window._theme_controller.set_mode(ThemeMode.SYSTEM)
        _dispose_window(self.window)
        asyncio.run(self.services.llm.close())
        self.services.external_localization.close()
        self.assertEqual({}, self.services.devices.shutdown_all())

    def test_save_task_always_asks_for_target_and_overwrites_same_name(self) -> None:
        opened = self.services.workflow_editing.open("startup-visible")
        self.window._render_sequence(opened.document.to_entries())
        with patch(
            "src.gui.controllers.main_window.ask_workflow_save",
            return_value=("save-as-smoke", True, True),
        ) as name_dialog:
            self.window.save_task()
            self.window._publish_current_sequence()
            self.window.save_task()

        self.assertEqual(2, name_dialog.call_count)
        self.assertEqual("startup-visible", name_dialog.call_args_list[0].kwargs["text"])
        self.assertEqual("save-as-smoke", name_dialog.call_args_list[1].kwargs["text"])
        self.assertFalse(name_dialog.call_args_list[0].kwargs["allow_remote"])
        self.assertTrue(name_dialog.call_args_list[1].kwargs["allow_remote"])
        self.assertEqual("save-as-smoke.workflow.json", self.services.workflow_editing.snapshot().workflow_name)
        self.assertEqual(2, self.services.composition.load_workflow("save-as-smoke").revision)
        self.assertTrue(self.services.composition.load_workflow("save-as-smoke").allow_remote)
        self.window.refresh_task_library()
        task_list = self.window.task_library_view.task_library_list
        rows = {task_list.item(index).data(Qt.ItemDataRole.UserRole): task_list.item(index)
                for index in range(task_list.count())}
        self.assertEqual("save-as-smoke (1 步)", rows["save-as-smoke.workflow.json"].text())
        self.assertIn("允许远程调用：是", rows["save-as-smoke.workflow.json"].toolTip())
        self.assertNotEqual(rows["save-as-smoke.workflow.json"].icon().cacheKey(),
                            rows["startup-visible.workflow.json"].icon().cacheKey())
        self.assertIn("允许远程调用：否", rows["startup-visible.workflow.json"].toolTip())
        self.assertEqual(1, self.services.composition.load_workflow("startup-visible").revision)
        with patch(
            "src.gui.controllers.main_window.ask_workflow_save",
            return_value=("save-as-smoke", False, True),
        ):
            self.window.save_task()
        self.window.refresh_task_library()
        updated = next(task_list.item(index) for index in range(task_list.count())
                       if task_list.item(index).data(Qt.ItemDataRole.UserRole) == "save-as-smoke.workflow.json")
        self.assertIn("允许远程调用：否", updated.toolTip())

    def test_edit_task_properties_without_opening_or_saving_canvas(self) -> None:
        before = self.services.workflow_editing.snapshot()
        self.window.refresh_task_library()
        tasks = self.window.task_library_view.task_library_list
        tasks.setCurrentRow(next(index for index in range(tasks.count())
                                 if tasks.item(index).data(Qt.ItemDataRole.UserRole) == "startup-visible.workflow.json"))
        self.assertTrue(self.window.task_library_view.properties_button.isEnabled())
        with patch("src.gui.controllers.main_window.ask_task_properties",
                   return_value=("renamed-properties", True, True)):
            self.window.edit_selected_task_properties()
        saved = self.services.composition.load_workflow("renamed-properties")
        self.assertTrue(saved.allow_remote)
        self.assertEqual("renamed-properties.workflow.json", tasks.currentItem().data(Qt.ItemDataRole.UserRole))
        self.assertEqual(before.document.root, self.services.workflow_editing.snapshot().document.root)
        with patch("src.gui.controllers.main_window.ask_task_properties",
                   return_value=("ignored", False, False)):
            self.window.edit_selected_task_properties()
        self.assertEqual(saved, self.services.composition.load_workflow("renamed-properties"))

    def test_save_task_rejects_empty_name(self) -> None:
        opened = self.services.workflow_editing.open("startup-visible")
        self.window._render_sequence(opened.document.to_entries())
        with (
            patch(
                "src.gui.controllers.main_window.ask_workflow_save",
                return_value=("   ", False, True),
            ),
            patch.object(self.window._notifications, "warning") as warning,
        ):
            self.window.save_task()

        self.assertEqual(1, self.services.composition.load_workflow("startup-visible").revision)
        warning.assert_called_once_with("流程名称不能为空")

    def test_cancel_save_task_does_not_modify_workflow(self) -> None:
        opened = self.services.workflow_editing.open("startup-visible")
        self.window._render_sequence(opened.document.to_entries())
        with patch(
            "src.gui.controllers.main_window.ask_workflow_save",
            return_value=("ignored", True, False),
        ):
            self.window.save_task()

        self.assertEqual(1, self.services.composition.load_workflow("startup-visible").revision)
        self.assertEqual("startup-visible", self.services.workflow_editing.snapshot().workflow_name)

    def test_repeated_save_as_inside_subworkflow_does_not_add_nesting(self) -> None:
        original_action = self.services.composition.load_workflow("startup-visible").to_entries()[0]
        self.services.composition.save_task(
            "flat-source",
            (
                SequenceItem.from_definition(original_action.definition),
                SequenceItem.from_definition(original_action.definition),
            ),
            origin="test",
        )
        source_name = "flat-source"
        for target_name in ("flat-copy", "flat-copy", "flat-copy-2"):
            subworkflow = self.services.workflow_editing.instantiate(source_name)
            canvas = self.window.workflow_view.sequence_list
            canvas.render_entries((subworkflow,))
            self.window._publish_current_sequence()
            self.assertTrue(canvas.enter_subworkflow(subworkflow.uuid))
            with patch(
                "src.gui.controllers.main_window.ask_workflow_save",
                return_value=(target_name, False, True),
            ):
                self.window.save_task()

            saved_entries = self.services.composition.load_workflow(target_name).to_entries()
            self.assertEqual(2, len(saved_entries))
            self.assertTrue(all(isinstance(entry, SequenceItem) for entry in saved_entries))
            self.assertEqual(2, len(canvas.get_entries()))
            self.assertTrue(all(isinstance(entry, SequenceItem) for entry in canvas.get_entries()))
            source_name = target_name

    def test_old_global_pipette_buttons_are_not_available(self) -> None:
        self.assertFalse(hasattr(self.window.device_control_view, "_pipette_button"))
        self.assertNotIn("pipette", self.services.devices.status())
        self.assertIsNotNone(self.window._end_effector_controls)

    def test_window_starts_with_shared_simulation_services(self) -> None:
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.services.simulation)
        self.assertEqual(GuiStartupState.READY, self.window.startup_state)
        device_state = self.window._device_view_model.snapshot()
        self.assertTrue(device_state.robot_ready)
        self.assertTrue(device_state.body_ready)
        self.assertTrue(device_state.relay_ready)
        self.assertTrue(self.services.devices.is_ready(ROBOT_SYSTEM))
        self.assertTrue(self.services.devices.is_ready(BODY_AXIS))
        self.assertTrue(self.services.devices.is_ready(RELAY_BANK))
        self.assertTrue(all(
            button.isEnabled() for button in self.window.device_control_view._relay_buttons
        ))
        self.assertTrue(
            self.window.ai_assistant_view.simulation_checkbox.isChecked()
        )
        self.assertFalse(
            self.window.ai_assistant_view.simulation_checkbox.isEnabled()
        )

        assistant = self.window.ai_assistant_view
        self.assertIs(assistant._ai_controller._llm_registry, self.services.llm)
        self.assertIs(assistant._voice_controller.llm_registry, self.services.llm)
        self.assertEqual(
            QSizePolicy.Policy.Expanding,
            assistant.chat_history.sizePolicy().verticalPolicy(),
        )
        self.assertGreater(assistant.chat_history.maximumHeight(), 1_000_000)
        self.assertTrue(assistant.simulation_checkbox.isHidden())
        self.assertEqual("模拟", assistant.mode_badge.text())
        self.assertTrue(assistant.skill_list.isHidden())
        self.assertIn(
            str(assistant.skill_list.count()),
            assistant.skill_toggle_button.text(),
        )
        assistant.skill_toggle_button.click()
        QApplication.processEvents()
        self.assertFalse(assistant.skill_list.isHidden())
        self.assertTrue(assistant.plan_card.isHidden())

        assistant._handle_interaction_event(
            {
                "type": "command_preview",
                "text": "已生成测试方案",
                "data": {
                    "preview_id": "preview-layout-test",
                    "version": 1,
                    "sequence": [{"type": "WAIT"}],
                },
            },
            source="dialog",
        )
        self.assertFalse(assistant.plan_card.isHidden())
        self.assertEqual("待执行方案 · 1 个步骤", assistant.plan_summary_label.text())
        assistant._reset_ui()
        self.assertTrue(assistant.plan_card.isHidden())
        self.assertIsNotNone(self.window.workflow_view.sequence_list)
        self.assertIsNotNone(self.window.device_status_view)
        self.assertIsNotNone(self.window.device_control_view)
        self.assertEqual(
            1,
            self.window.task_library_view.task_library_list.count(),
        )
        self.assertEqual(
            "startup-visible.workflow.json",
            self.window.task_library_view.task_library_list.item(0).data(
                Qt.ItemDataRole.UserRole
            ),
        )
        self.assertEqual(
            "startup-visible (1 步)",
            self.window.task_library_view.task_library_list.item(0).text(),
        )
        for removed_alias in (
            "sequence_list",
            "control_panel",
            "task_composer_list",
            "ai_assistant_widget",
            "robot1_status_indicator",
            "gripper_open_btn",
        ):
            self.assertFalse(hasattr(self.window, removed_alias))

    def test_window_uses_custom_title_bar_with_embedded_menu(self) -> None:
        title_bar = self.window.application_title_bar

        self.assertTrue(
            self.window.windowFlags() & Qt.WindowType.FramelessWindowHint
        )
        self.assertIs(title_bar.menu_bar, self.window.application_menu_bar)
        self.assertEqual(APPLICATION_NAME, self.window.windowTitle())
        self.assertFalse(hasattr(title_bar, "title_label"))
        self.assertFalse(title_bar.icon_label.pixmap().isNull())
        self.assertEqual("最小化", title_bar.minimize_button.accessibleName())
        self.assertEqual("最大化", title_bar.maximize_button.accessibleName())
        self.assertEqual("关闭", title_bar.close_button.accessibleName())
        self.assertTrue(self.window.mask().isEmpty())
        self.assertEqual("rounded", title_bar.property("windowCorners"))
        self.assertEqual(
            "rounded",
            self.window.workbench_view.status_bar.property("windowCorners"),
        )
        restored_image = self.window.grab().toImage()
        self.assertEqual(0, restored_image.pixelColor(0, 0).alpha())
        self.assertEqual(
            0,
            restored_image.pixelColor(
                restored_image.width() - 1,
                restored_image.height() - 1,
            ).alpha(),
        )
        self.assertGreater(
            restored_image.pixelColor(restored_image.width() // 2, 0).alpha(),
            0,
        )
        self.assertEqual(
            255,
            restored_image.pixelColor(
                restored_image.width() // 2,
                title_bar.height() + 8,
            ).alpha(),
        )

        title_bar.maximize_button.click()
        QApplication.processEvents()
        self.assertTrue(self.window.isMaximized())
        self.assertEqual("还原", title_bar.maximize_button.accessibleName())
        self.assertTrue(self.window.mask().isEmpty())
        self.assertEqual("square", title_bar.property("windowCorners"))
        maximized_image = self.window.grab().toImage()
        self.assertGreater(maximized_image.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(
            maximized_image.pixelColor(
                maximized_image.width() - 1,
                maximized_image.height() - 1,
            ).alpha(),
            0,
        )

        title_bar.maximize_button.click()
        QApplication.processEvents()
        self.assertFalse(self.window.isMaximized())
        self.assertEqual("最大化", title_bar.maximize_button.accessibleName())
        self.assertTrue(self.window.mask().isEmpty())
        self.assertEqual("rounded", title_bar.property("windowCorners"))

    def test_create_action_from_toolbar_with_sidebar_closed_keeps_the_canvas(self) -> None:
        workbench = self.window.workbench_view
        library = self.window.action_library_view
        editor = self.window.workflow_view
        if workbench.active_side_page != "actions":
            workbench.toggle_side_page("actions")
        library.action_tree.select_category(ActionType.MOVE)
        workbench.toggle_side_page("actions")
        QApplication.processEvents()
        self.assertFalse(workbench.side_stack.isVisible())
        before = self.services.workflow_editing.snapshot()
        actions = self.services.composition.list_actions()
        button = editor.control_panel.create_action_btn
        self.assertTrue(button.isVisible())

        def choose_wait() -> None:
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            menu = editor.create_action_menu
            command = next(item for item in menu.actions() if item.text() == "执行类")
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(command).center())

        with patch("src.gui.controllers.main_window.choose_item", return_value=("", False)):
            choose_wait()
        self.assertEqual(actions, self.services.composition.list_actions())
        self.assertIs(ActionType.MOVE, library.current_category_type())

        def save_wait() -> None:
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, ActionConfigDialog):
                return
            try:
                dialog.name_input.setText("快捷等待")
                buttons = dialog.findChild(QDialogButtonBox)
                QTest.mouseClick(buttons.button(QDialogButtonBox.StandardButton.Ok), Qt.MouseButton.LeftButton)
            finally:
                if dialog.isVisible():
                    dialog.reject()

        with patch("src.gui.controllers.main_window.choose_item", return_value=("等待", True)):
            QTimer.singleShot(0, save_wait)
            choose_wait()
        stored = self.services.composition.list_actions()
        self.assertEqual(len(actions) + 1, len(stored))
        self.assertEqual("快捷等待", stored[-1].name)
        self.assertIs(ActionType.WAIT, stored[-1].type)
        self.assertTrue(_wait_until(lambda: library.selected_action() == stored[-1]))
        self.assertFalse(workbench.side_stack.isVisible())
        self.assertIsNone(workbench.active_side_page)
        self.assertEqual(before.document.root, self.services.workflow_editing.snapshot().document.root)

    def _click_canvas_plus(self, scene_position: QPointF) -> None:
        editor = self.window.workflow_view
        canvas = editor.sequence_list
        canvas.fit_workflow()
        QApplication.processEvents()
        QTest.mouseClick(
            canvas.view.viewport(), Qt.MouseButton.LeftButton,
            pos=canvas.view.mapFromScene(scene_position),
        )
        self.assertIs(QApplication.activePopupWidget(), editor.insertion_menu)
        self.assertIsNone(QApplication.activeModalWidget())

    def _choose_insert_kind(self, kind: InsertKind) -> None:
        menu = self.window.workflow_view.insertion_menu
        command = next(action for action in menu.actions() if action.data() is kind)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(command).center())
        QApplication.processEvents()
        self.assertFalse(menu.isVisible())

    def test_canvas_plus_click_opens_picker_and_inserts_selected_action(self) -> None:
        action = ActionDefinition(
            id="plus-click-action",
            name="加号插入测试",
            type=ActionType.WAIT,
            parameters={"wait_seconds": 1.0},
        )
        self.window.actions[ActionType.WAIT] = [action]
        editor = self.window.workflow_view
        canvas = editor.sequence_list
        canvas.render_entries(())
        insertion = next(item for item in canvas.scene.items() if isinstance(item, InsertionItem))
        center = insertion.sceneBoundingRect().center()

        def confirm_action() -> None:
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, ActionPickerDialog):
                dialog.action_list.setCurrentRow(0)
                dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).click()

        self._click_canvas_plus(center)
        self.assertEqual(
            ["基础动作", "创建循环", "创建并行"],
            [command.text() for command in editor.insertion_menu.actions()],
        )
        QTest.keyClick(editor.insertion_menu, Qt.Key.Key_Escape)
        self.assertFalse(editor.insertion_menu.isVisible())
        self.assertEqual([], canvas.get_entries())
        self.assertFalse(canvas._undo_stack.canUndo())
        self._click_canvas_plus(center)
        QTimer.singleShot(0, confirm_action)
        self._choose_insert_kind(InsertKind.ACTION)
        self.assertEqual(1, canvas.entry_count())
        inserted = canvas.get_entries()[0]
        self.assertIsInstance(inserted, SequenceItem)
        self.assertEqual("plus-click-action", inserted.definition.id)
        canvas.undo()
        self.assertEqual([], canvas.get_entries())

    def test_canvas_plus_does_not_insert_into_replaced_workflow(self) -> None:
        canvas = self.window.workflow_view.sequence_list
        canvas.render_entries(())
        replacement = LoopBlock("different", [], 3)

        def replace_during_dialog() -> None:
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, BlockCountDialog):
                canvas.render_entries([replacement])
                dialog.accept()

        self._click_canvas_plus(canvas._insertion_items[0].sceneBoundingRect().center())
        QTimer.singleShot(0, replace_during_dialog)
        with patch.object(self.window._notifications, "warning") as warning:
            self._choose_insert_kind(InsertKind.LOOP)
        warning.assert_called_once()
        self.assertEqual([replacement], canvas.get_entries())
        self.assertFalse(canvas._undo_stack.canUndo())

    def test_canvas_plus_creates_nested_containers_without_library_actions(self) -> None:
        canvas = self.window.workflow_view.sequence_list
        self.window.actions.clear()
        canvas.render_entries(())
        selected = []

        def click_plus(
            scene_position: QPointF, kind: InsertKind, count: int, *, cancel: bool = False,
        ) -> None:
            def enter_count() -> None:
                dialog = QApplication.activeModalWidget()
                if not isinstance(dialog, BlockCountDialog):
                    return
                dialog.count.setValue(count)
                selected.append(dialog.windowTitle())
                role = QDialogButtonBox.StandardButton
                button = dialog.buttons.button(role.Cancel if cancel else role.Ok)
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)

            self._click_canvas_plus(scene_position)
            QTimer.singleShot(0, enter_count)
            self._choose_insert_kind(kind)

        center = canvas._insertion_items[0].sceneBoundingRect().center()
        self._click_canvas_plus(center)
        with patch.object(self.window._notifications, "warning") as warning:
            self._choose_insert_kind(InsertKind.ACTION)
        self.assertIn("新建基础动作", warning.call_args.args[0])
        click_plus(center, InsertKind.PARALLEL, 3, cancel=True)
        self.assertEqual([], canvas.get_entries())
        self.assertFalse(canvas._undo_stack.canUndo())
        click_plus(center, InsertKind.PARALLEL, 3)
        (fork,) = canvas.get_entries()
        self.assertIsInstance(fork, ParallelBlock)
        self.assertEqual(3, len(fork.branches))
        point = QPointF(
            PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2,
            PARALLEL_BODY_TOP - PARALLEL_CHILD_GAP / 2,
        )
        click_plus(canvas._node_items[fork.uuid].mapToScene(point), InsertKind.LOOP, 5)
        (loop,) = canvas.get_entries()[0].branches[0].items
        self.assertIsInstance(loop, LoopBlock)
        self.assertEqual(5, loop.repeat_count)
        self.assertTrue(canvas.enter_parallel_branch(fork.uuid, fork.branches[0].branch_id))
        node = canvas._node_items[loop.uuid]
        point = QPointF(node.node_width / 2, LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP / 2)
        click_plus(node.mapToScene(point), InsertKind.PARALLEL, 2)
        nested = self.services.workflow_editing.snapshot().document.to_entries()[0]
        self.assertEqual(2, len(nested.branches[0].items[0].items[0].branches))
        self.assertEqual(["创建并行", "创建并行", "创建循环", "创建并行"], selected)
        canvas.undo()
        self.assertEqual([loop], canvas.current_scope_entries())
        wait = ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 0.1})
        canvas.insert_action_into_loop(loop.uuid, 0, wait)
        canvas.leave_scope()
        for branch in fork.branches[1:]:
            canvas.insert_action_into_parallel(fork.uuid, branch.branch_id, 0, wait)
        with patch(
            "src.gui.controllers.main_window.ask_workflow_save",
            return_value=("from-plus", False, True),
        ):
            self.window.save_task()
        reopened = self.services.workflow_editing.open("from-plus").document
        (stored,) = reopened.to_entries()
        self.assertEqual(fork.uuid, stored.uuid)
        self.assertEqual([b.branch_id for b in fork.branches], [b.branch_id for b in stored.branches])
        self.assertEqual(5, stored.branches[0].items[0].repeat_count)
        self.services.workflow_compiler.compile(reopened)

    def test_workbench_keeps_canvas_and_safety_commands_available(self) -> None:
        workbench = self.window.workbench_view
        self.assertEqual(
            {"tasks", "actions", "assistant", "teaching"},
            set(workbench.activity_bar.buttons),
        )
        resource_button = workbench.activity_bar.buttons["tasks"]

        if workbench.active_side_page != "tasks":
            resource_button.click()
            QApplication.processEvents()

        self.assertEqual("tasks", workbench.active_side_page)
        self.assertTrue(self.window.task_library_view.isVisible())
        resource_button.click()
        QApplication.processEvents()
        self.assertFalse(workbench.side_stack.isVisible())
        self.assertTrue(self.window.workflow_view.sequence_list.isVisible())
        controls = self.window.workflow_view.control_panel
        for button in (
            controls.stop_btn,
            controls.quick_stop_btn,
            controls.emergency_stop_btn,
        ):
            self.assertTrue(button.isVisible())
            self.assertGreaterEqual(button.height(), 44)

        workbench.status_bar.buttons["poses"].click()
        QApplication.processEvents()
        self.assertEqual("poses", workbench.active_bottom_page)
        self.assertTrue(self.window.device_pose_view.isVisible())

    def test_theme_menu_switches_the_single_application_theme(self) -> None:
        self.window._theme_actions[ThemeMode.DARK].trigger()

        self.assertTrue(
            _wait_until(
                lambda: self.window._theme_controller.mode is ThemeMode.DARK
            )
        )
        self.assertTrue(self.window._theme_actions[ThemeMode.DARK].isChecked())
        self.assertEqual(
            QColor("#0f172a"),
            QApplication.palette().color(QPalette.ColorRole.Window),
        )

        self.window.close()
        QApplication.processEvents()

        self.assertEqual(GuiStartupState.CLOSED, self.window.startup_state)

    def test_top_menu_commands_share_one_nonempty_shortcut_registry(self) -> None:
        expected_command_ids = {
            definition.command_id for definition in DEFAULT_SHORTCUTS
        }

        self.assertEqual(expected_command_ids, set(self.window._menu_actions))
        self.assertIn("view.shortcuts", self.window._menu_actions)
        self.assertIn("help.about", self.window._menu_actions)
        menus = {
            menu.title(): menu
            for menu in self.window.application_menu_bar._buttons
        }
        self.assertIn("帮助", menus)
        self.assertIn(self.window._menu_actions["device.tube_racks"], menus["设备"].actions())
        self.assertNotIn(
            "快捷键设置…",
            [action.text() for action in menus["视图"].actions()],
        )
        self.assertEqual(
            ["快捷键设置…", "关于 机器人工作流控制台"],
            [
                action.text()
                for action in menus["帮助"].actions()
                if not action.isSeparator()
            ],
        )
        for command_id, action in self.window._menu_actions.items():
            with self.subTest(command=command_id):
                self.assertFalse(action.shortcut().isEmpty())
                self.assertIn(self.window, action.associatedObjects())

    def test_workflow_up_command_follows_the_current_canvas_and_shared_shortcut(self) -> None:
        canvas = self.window.workflow_view.sequence_list
        command = self.window._menu_actions["view.workflow_up"]
        self.assertIs(command, canvas.breadcrumb.back_action)
        self.assertFalse(command.isEnabled())
        self.window.task_library_view.task_library_list.setCurrentRow(0)
        self.window.insert_selected_task()
        [task] = canvas.get_entries()
        self.assertTrue(canvas.enter_subworkflow(task.uuid))
        QApplication.processEvents()
        self.assertTrue(command.isEnabled())
        self.assertIn(command.shortcut().toString(), canvas.breadcrumb.back_button.toolTip())
        QTest.keySequence(canvas.view.viewport(), command.shortcut())
        QApplication.processEvents()
        self.assertFalse(command.isEnabled())
        self.assertEqual((task.uuid,), canvas.selected_entry_ids())
        self.assertEqual([task], canvas.current_scope_entries())

    def test_window_shortcut_remains_active_with_custom_title_bar(self) -> None:
        workbench = self.window.workbench_view
        self.assertIsNotNone(workbench.active_side_page)

        QTest.keyClick(
            self.window,
            Qt.Key.Key_B,
            Qt.KeyboardModifier.ControlModifier,
        )
        QApplication.processEvents()

        self.assertIsNone(workbench.active_side_page)

    def test_non_modal_problem_uses_one_corner_toast_instead_of_status_text(self) -> None:
        toast = self.window.workbench_view.notification_toast
        details = "第一行错误\n必要设备未就绪: robot-system " + "诊断详情 " * 100

        self.window._notifications.error(details, modal=False)
        QApplication.processEvents()

        self.assertTrue(toast.isVisible())
        self.assertNotIn("\n", toast.message_label.text())
        self.assertTrue(toast.message_label.text().endswith("…"))
        self.assertEqual(details.strip(), toast.message_label.toolTip())
        self.assertFalse(hasattr(self.window.workbench_view.status_bar, "message_label"))

    def test_typed_notifications_update_problem_counts_and_shared_log_filter(self) -> None:
        status_bar = self.window.workbench_view.status_bar
        initial_errors = self.window.log_widget.error_count
        initial_warnings = self.window.log_widget.warning_count

        self.window._notifications.warning("smoke warning", modal=False)
        self.window._notifications.error("smoke error", modal=False)
        QApplication.processEvents()

        self.assertEqual(initial_errors + 1, self.window.log_widget.error_count)
        self.assertEqual(initial_warnings + 1, self.window.log_widget.warning_count)
        self.assertEqual(
            str(initial_errors + 1),
            status_bar.log_problem_buttons[LogFilter.ERRORS].text(),
        )
        self.assertEqual(
            str(initial_warnings + 1),
            status_bar.log_problem_buttons[LogFilter.WARNINGS].text(),
        )

        status_bar.log_problem_buttons[LogFilter.ERRORS].click()
        QApplication.processEvents()
        self.assertEqual(LogFilter.ERRORS, self.window.log_widget.active_filter)
        self.assertIn("smoke error", self.window.log_widget.toPlainText())
        self.assertNotIn("smoke warning", self.window.log_widget.toPlainText())

        status_bar.log_problem_buttons[LogFilter.WARNINGS].click()
        QApplication.processEvents()
        self.assertEqual(LogFilter.WARNINGS, self.window.log_widget.active_filter)
        self.assertIn("smoke warning", self.window.log_widget.toPlainText())
        self.assertNotIn("smoke error", self.window.log_widget.toPlainText())

    def test_pose_refresh_does_not_wait_or_queue_behind_a_slow_read(self) -> None:
        self.assertTrue(_wait_until(lambda: self.window.robot_pose_cache["robot2"] is not None))
        self.window.pose_timer.setInterval(60_000)
        gui_thread = get_ident()
        query = self.services.robot_query
        original = query.try_read_state
        entered, release = Event(), Event()
        calls = []
        delivered = []
        self.window._pose_poller.sampled.connect(lambda _poses: delivered.append(get_ident()))

        def read(name):
            calls.append((name, get_ident()))
            entered.set()
            release.wait(3)
            return original(name)

        with patch.object(query, "try_read_state", side_effect=read):
            try:
                self.window.refresh_arm_poses()
                self.assertTrue(entered.wait(2))
                for _ in range(10):
                    self.window.device_pose_view.refresh_requested.emit()
                tick = Event()
                QTimer.singleShot(0, tick.set)
                self.assertTrue(_wait_until(tick.is_set))
                self.assertEqual(len(calls), 1)
                self.assertNotEqual(calls[0][1], gui_thread)
                self.assertFalse(delivered)
            finally:
                release.set()
            self.assertTrue(_wait_until(lambda: bool(delivered)))
            self.assertEqual([name for name, _ in calls], ["robot1", "robot2"])
            self.assertEqual(delivered, [gui_thread])

    def test_short_remote_run_discards_inflight_sample_and_resamples_after_it_returns(self) -> None:
        self.assertTrue(_wait_until(lambda: self.window.robot_pose_cache["robot2"] is not None))
        self.window.pose_timer.setInterval(60_000)  # no periodic retry during this test
        query = self.services.robot_query
        original = query.try_read_state
        entered, release = Event(), Event()
        delivered = []
        self.window._pose_poller.sampled.connect(delivered.append)

        def read(name):
            state = original(name)
            if not entered.is_set():
                entered.set()
                release.wait(5)
                return replace(state, pose=replace(state.pose, x_m=0.123))
            return state

        with patch.object(query, "try_read_state", side_effect=read) as reader:
            try:
                self.window.refresh_arm_poses()
                self.assertTrue(entered.wait(2))
                handle = self.services.execution.start_entries(
                    [SequenceItem.from_definition(ActionDefinition(
                        "test", "wait", ActionType.WAIT, {"wait_seconds": 30},
                    ))],
                    origin="tcp",
                )
                self.assertTrue(_wait_until(lambda: not self.window.pose_timer.isActive()))
                handle.cancel()
                self.assertEqual(handle.wait(2).state, ExecutionState.CANCELLED)
                self.assertTrue(_wait_until(self.window.pose_timer.isActive))
                reader.assert_called_once_with("robot1")
            finally:
                release.set()
            self.assertTrue(_wait_until(lambda: bool(delivered)))
            self.assertEqual(delivered, [{"robot1": [0.0] * 6, "robot2": [0.0] * 6}])
            self.assertEqual(reader.call_count, 3)

    def test_closing_during_pose_read_discards_late_result_and_skips_second_arm(self) -> None:
        self.assertTrue(_wait_until(lambda: self.window.robot_pose_cache["robot2"] is not None))
        query = self.services.robot_query
        original = query.try_read_state
        entered, release = Event(), Event()
        delivered = []
        self.window._pose_poller.sampled.connect(delivered.append)

        def read(name):
            entered.set()
            release.wait(3)
            return original(name)

        with patch.object(query, "try_read_state", side_effect=read) as reader:
            try:
                self.window.refresh_arm_poses()
                self.assertTrue(entered.wait(2))
                self.window.prepare_shutdown()
            finally:
                release.set()
            self.window._pose_poller.shutdown()
            QApplication.processEvents()
            self.assertEqual(delivered, [])
            reader.assert_called_once_with("robot1")
            self.assertFalse(self.window.pose_timer.isActive())

    def test_buttons_drive_pause_resume_and_cancel_through_shared_runtime(self) -> None:
        item = SequenceItem.from_definition(
            ActionDefinition(
                id="gui-simulation-wait",
                name="GUI simulation wait",
                type=ActionType.WAIT,
                parameters={"wait_seconds": 5.0},
            )
        )
        self.services.composition.replace_sequence(
            [item],
            origin="gui-smoke-test",
        )
        self.assertTrue(
            _wait_until(
                lambda: self.window.workflow_view.sequence_list.entry_count() == 1
            )
        )

        self.window.workflow_view.control_panel.start_btn.click()
        self.assertTrue(
            _wait_until(
                lambda: (
                    self.services.execution.snapshot().state
                    is ExecutionState.RUNNING
                    and self.window.workflow_view.control_panel.pause_btn.isEnabled()
                )
            )
        )

        self.window.workflow_view.control_panel.pause_btn.click()
        self.assertTrue(
            _wait_until(
                lambda: self.services.execution.snapshot().state
                is ExecutionState.PAUSED
            )
        )
        self.assertIn(
            "继续",
            self.window.workflow_view.control_panel.pause_btn.toolTip(),
        )

        self.window.workflow_view.control_panel.pause_btn.click()
        self.assertTrue(
            _wait_until(
                lambda: self.services.execution.snapshot().state
                is ExecutionState.RUNNING
            )
        )

        self.window.workflow_view.control_panel.stop_btn.click()
        self.assertTrue(
            _wait_until(
                lambda: self.services.execution.snapshot().state
                is ExecutionState.CANCELLED
            )
        )
        self.assertTrue(
            _wait_until(
                lambda: "序列执行失败或已停止"
                in self.window.log_widget.toPlainText()
            )
        )
        self.assertEqual(
            "暂停",
            self.window.workflow_view.control_panel.pause_btn.toolTip(),
        )
        self.assertEqual({}, self.services.resources.snapshot())

    def test_saved_task_can_be_inserted_as_editable_subworkflow(self) -> None:
        library = self.window.task_library_view.task_library_list
        library.setCurrentRow(0)

        self.window.insert_selected_task()

        entries = self.window.workflow_view.sequence_list.get_entries()
        self.assertEqual(1, len(entries))
        self.assertEqual("startup-visible", entries[0].name)
        self.assertTrue(entries[0].source_workflow_id)

    def test_library_insertions_follow_the_selected_card_inside_branches_and_loops(self) -> None:
        canvas = self.window.workflow_view.sequence_list
        library = self.window.task_library_view
        library.task_library_list.setCurrentRow(0)
        action = ActionDefinition(
            "delay", "等待", ActionType.WAIT, {"wait_seconds": 0.1},
            robot_profile_id=self.services.workflow_editing.snapshot().document.robot_profile_id,
        )
        first, last, other, tail = [SequenceItem(str(i), action) for i in range(4)]
        for block in (
            ParallelBlock("parallel", [
                ParallelBranch("left", [other]), ParallelBranch("right", [first, last]),
            ]),
            LoopBlock("loop", [first, last], 3),
        ):
            with self.subTest(kind=block.uuid):
                canvas.render_entries([block, tail])
                canvas._on_node_focused(block.uuid, first.uuid, False)
                menu = self.window.action_library_view._create_action_context_menu(action)
                next(a for a in menu.actions() if a.text() == "插入到画布").trigger()
                inserted = canvas.current_entry()
                self.assertEqual(action, inserted.definition)
                self.assertNotEqual(first.uuid, inserted.uuid)
                library.insert_button.click()
                updated, end = self.services.workflow_editing.snapshot().document.to_entries()
                self.assertEqual(tail, end)
                if isinstance(updated, ParallelBlock):
                    self.assertEqual([other], updated.branches[0].items)
                    children = updated.branches[1].items
                else:
                    children = updated.items
                self.assertEqual([first, inserted, canvas.current_entry(), last], children)
                self.assertEqual("startup-visible", children[2].name)
                canvas.undo()
                canvas.undo()
                self.assertEqual([block, tail], canvas.get_entries())

    def test_toolbar_reorders_branch_children_without_reordering_the_published_workflow(self) -> None:
        action = ActionDefinition(
            "wait", "等待", ActionType.WAIT, {"wait_seconds": 0.1},
            robot_profile_id=self.services.workflow_editing.snapshot().document.robot_profile_id,
        )
        before, first, second, other, after = [SequenceItem(str(i), action) for i in range(5)]
        block = ParallelBlock("fork", [
            ParallelBranch("a", [first, second]), ParallelBranch("b", [other]),
        ])
        editor = self.window.workflow_view
        canvas = editor.sequence_list
        canvas.render_entries([before, block, after])
        canvas.fit_workflow()
        QApplication.processEvents()
        point = QPointF(
            PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2,
            PARALLEL_BODY_TOP + PARALLEL_CHILD_HEIGHT / 2,
        )
        scene_point = canvas._node_items["fork"].mapToScene(point)
        QTest.mouseClick(
            canvas.view.viewport(), Qt.MouseButton.LeftButton,
            pos=canvas.view.mapFromScene(scene_point),
        )
        editor.control_panel.move_down_clicked.emit()
        start, moved, end = self.services.workflow_editing.snapshot().document.to_entries()
        self.assertEqual((before, after), (start, end))
        self.assertEqual([second, first], moved.branches[0].items)
        self.assertEqual([other], moved.branches[1].items)
        editor.control_panel.move_down_clicked.emit()
        self.assertEqual([start, moved, end], canvas.get_entries())
        editor.control_panel.move_up_clicked.emit()
        self.assertEqual([before, block, after], canvas.get_entries())

    def test_toolbar_can_group_a_whole_branch_but_not_clear_or_edit_it_as_one_action(self) -> None:
        editor = self.window.workflow_view
        canvas = editor.sequence_list
        wait = ActionDefinition(
            "wait", "等待", ActionType.WAIT, {"wait_seconds": 0.1},
            robot_profile_id=self.services.workflow_editing.snapshot().document.robot_profile_id,
        )
        block = ParallelBlock("fork", [
            ParallelBranch("a", [SequenceItem("first", wait), SequenceItem("second", wait)]),
            ParallelBranch("b", [SequenceItem("other", wait)]),
        ])
        canvas.render_entries([block])
        canvas._on_node_focused("fork", "first", False)
        canvas._on_node_focused("fork", "second", True)
        with patch.object(self.window._notifications, "warning") as warning:
            editor.control_panel.delete_clicked.emit()
            editor.control_panel.edit_clicked.emit()
            QTest.keyClick(canvas.view.viewport(), Qt.Key.Key_Delete)
        delete, edit, keyboard = warning.call_args_list
        self.assertIn("至少保留一个节点", delete.args[0])
        self.assertIn("一次只能修改一个节点", edit.args[0])
        self.assertEqual(delete, keyboard)
        self.assertEqual(("first", "second"), canvas.selected_entry_ids())
        self.assertEqual([block], canvas.get_entries())
        with patch("src.gui.controllers.main_window.ask_integer", return_value=(3, True)):
            editor.control_panel.repeat_clicked.emit()
        [published] = self.services.workflow_editing.snapshot().document.to_entries()
        [loop] = published.branches[0].items
        self.assertEqual((3, block.branches[0].items), (loop.repeat_count, loop.items))
        self.assertEqual(block.branches[1], published.branches[1])
        editor.control_panel.undo_btn.click()
        self.assertEqual((block,), self.services.workflow_editing.snapshot().document.to_entries())
        self.assertEqual(("first", "second"), canvas.selected_entry_ids())

    def test_toolbar_groups_saved_tasks_for_save_and_simulated_execution(self) -> None:
        self.window.task_library_view.task_library_list.setCurrentRow(0)
        self.window.insert_selected_task()
        self.window.insert_selected_task()
        editor = self.window.workflow_view
        canvas = editor.sequence_list
        canvas.fit_workflow()
        QApplication.processEvents()
        first, second = [
            canvas.view.mapFromScene(canvas._node_items[entry.uuid].sceneBoundingRect().center())
            for entry in canvas.get_entries()
        ]
        viewport = canvas.view.viewport()
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=first)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, second)
        self.assertTrue(editor.control_panel.parallel_btn.isEnabled())
        QTest.mouseClick(editor.control_panel.parallel_btn, Qt.MouseButton.LeftButton)
        with patch(
            "src.gui.controllers.main_window.ask_workflow_save",
            return_value=("parallel-smoke", False, True),
        ):
            editor.control_panel.save_btn.click()
        saved = self.services.workflow_editing.open("parallel-smoke").document
        (block,) = saved.to_entries()
        self.assertIsInstance(block, ParallelBlock)
        self.assertEqual(2, len(block.branches))
        self.window._render_sequence(saved.to_entries())
        editor.control_panel.start_btn.click()
        self.assertTrue(_wait_until(
            lambda: self.services.execution.snapshot().state is ExecutionState.SUCCEEDED,
            timeout_seconds=4.0,
        ))
        self.assertTrue(_wait_until(lambda: not canvas.execution_mapping_active))

    def test_ai_widget_uses_narrow_signals_without_main_window_reference(self) -> None:
        item = SequenceItem.from_definition(
            ActionDefinition(
                id="ai-signal-item",
                name="AI signal item",
                type=ActionType.WAIT,
                parameters={"wait_seconds": 1.0},
            )
        )

        self.assertFalse(hasattr(self.window.ai_assistant_view, "_main_window"))
        self.window.ai_assistant_view.sequence_visualization_requested.emit(
            [item],
            True,
            0,
        )

        entries = self.services.workflow_editing.snapshot().document.to_entries()
        self.assertEqual("ai-signal-item", entries[0].definition.id)

    def test_execution_from_selection_confirms_and_only_runs_suffix(self) -> None:
        from src.domain.models import SequenceItemStatus

        items = [SequenceItem(f"start-{index}", ActionDefinition(
            id=f"wait-{index}", name=f"Wait {index}", type=ActionType.WAIT,
            parameters={"wait_seconds": 10 if index == 0 else .1},
        )) for index in range(3)]
        self.services.composition.replace_sequence(items, origin="start-test")
        before = self.services.workflow_editing.snapshot().document.to_dict()
        canvas = self.window.workflow_view.sequence_list
        command = self.window._menu_actions["execution.start_selected"]
        self.assertFalse(command.isEnabled())
        canvas.set_current_entry_row(1)
        self.assertTrue(command.isEnabled())
        with patch.object(self.window._notifications, "confirm", return_value=False) as confirm:
            command.trigger()
        self.assertIn("Wait 1", confirm.call_args.args[0])
        self.assertIn("跳过前面 1", confirm.call_args.args[0])
        self.assertFalse(self.services.execution.snapshot().active)
        self.assertFalse(canvas.execution_mapping_active)
        with patch.object(self.window._notifications, "confirm", return_value=True):
            canvas.request_execution_from_selection()
        self.assertFalse(command.isEnabled())
        self.assertTrue(_wait_until(lambda:
            self.services.execution.snapshot().state is ExecutionState.SUCCEEDED))
        self.assertTrue(_wait_until(lambda: not canvas.execution_mapping_active))
        rendered = canvas.get_entries()
        self.assertEqual(SequenceItemStatus.PENDING, rendered[0].status)
        self.assertTrue(canvas._node_items[items[0].uuid].execution_skipped)
        self.assertTrue(all(entry.status is SequenceItemStatus.SUCCESS for entry in rendered[1:]))
        self.assertEqual(before, self.services.workflow_editing.snapshot().document.to_dict())

    def test_close_requests_execution_cancel_without_blocking_visible_gui(self) -> None:
        item = SequenceItem.from_definition(
            ActionDefinition(
                id="close-cancel-wait",
                name="Close cancel wait",
                type=ActionType.WAIT,
                parameters={"wait_seconds": 5.0},
            )
        )
        self.services.composition.replace_sequence([item], origin="close-test")
        self.window.start_execution()
        self.assertTrue(
            _wait_until(
                lambda: self.services.execution.snapshot().state
                is ExecutionState.RUNNING
            )
        )

        started_at = monotonic()
        self.window.close()
        QApplication.processEvents()

        self.assertLess(monotonic() - started_at, 0.5)
        self.assertIn(
            self.services.execution.snapshot().state,
            {ExecutionState.CANCELLING, ExecutionState.CANCELLED},
        )
        self.assertIn(
            "应用正在关闭，后台资源将按顺序释放...",
            [
                notification.message
                for notification in self.window._notifications.snapshot().history
            ],
        )

    def test_button_interruption_finishes_run_and_clears_canvas_running_status(self) -> None:
        from src.devices import TrajectoryInterruptedError
        from src.domain.models import SequenceItemStatus

        entered = Event()
        interrupt = Event()
        path = self.services.trajectory_teaching.trajectory_directory("robot1") / "interrupt.txt"
        path.write_text("trajectory", encoding="utf-8")
        items = [SequenceItem.from_definition(ActionDefinition(
            id=f"trajectory-{index}", name=f"trajectory-{index}",
            type=ActionType.TRAJECTORY,
            parameters={"robot": "robot1", "file_path": str(path)},
        )) for index in range(2)]

        def playback(*_args):
            entered.set()
            if not interrupt.wait(3):
                raise RuntimeError("test interruption was not signalled")
            raise TrajectoryInterruptedError("button interrupted")

        with patch("src.devices.runtime.fakes.SimulatedRobotSystem.send_trajectory",
                   side_effect=playback) as send:
            self.services.composition.replace_sequence(items, origin="test")
            self.window.start_execution()
            try:
                self.assertTrue(_wait_until(entered.is_set))
                self.assertTrue(_wait_until(lambda:
                    self.window.workflow_view.sequence_list.get_entries()[0].status
                    is SequenceItemStatus.RUNNING))
            finally:
                interrupt.set()
            self.assertTrue(_wait_until(lambda:
                self.services.execution.snapshot().state is ExecutionState.CANCELLED))
            self.assertTrue(_wait_until(lambda:
                not self.window.workflow_view.sequence_list.execution_mapping_active))
            self.assertEqual(1, send.call_count)
        self.assertTrue(all(item.status is SequenceItemStatus.PENDING
                            for item in self.window.workflow_view.sequence_list.get_entries()))

    def test_trajectory_recording_uses_configured_storage_without_save_dialog(self) -> None:
        from src.gui.controllers.trajectory_dialog import RecordingPhase
        with (
            patch.object(self.window._notifications, "info"),
            patch("src.gui.controllers.main_window.QFileDialog.getSaveFileName") as save_dialog,
            patch("src.gui.app_dialogs.AppDialog.exec", side_effect=AssertionError("nested exec")),
        ):
            self.window.record_trajectory("robot1")
            dialog = self.window._recording_dialog
            self.assertIsNotNone(dialog)
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.RECORDING))
            dialog.accept()
            self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
            saved_path = Path(dialog.saved_path)
        self.assertEqual(self.services.trajectory_teaching.trajectory_directory("robot1"),
                         saved_path.parent)
        self.assertTrue(saved_path.is_file())
        save_dialog.assert_not_called()

    def test_cancel_recording_releases_session_without_saving(self) -> None:
        from src.gui.controllers.trajectory_dialog import RecordingPhase
        with patch.object(self.services.trajectory_teaching, "stop_and_save") as save:
            self.window.record_trajectory("robot1")
            dialog = self.window._recording_dialog
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.RECORDING))
            dialog.reject()
            self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
        self.assertFalse(self.services.trajectory_teaching.active)
        save.assert_not_called()

    def test_recorded_fmv_is_named_and_added_to_trajectory_library(self) -> None:
        from src.gui.controllers.trajectory_dialog import RecordingPhase
        from src.devices.runtime.arm_models import TrajectoryRecordingResult
        directory = self.services.trajectory_teaching.trajectory_directory("robot2")
        path = directory / "recorded_R.fmv"
        path.write_text("PoinType=9@1\\n", encoding="utf-8")

        def save():
            self.services.trajectory_teaching.cancel()
            return TrajectoryRecordingResult(path, 1, ())

        with (
            patch.object(self.services.trajectory_teaching, "stop_and_save", side_effect=save),
            patch.object(self.window._notifications, "info"),
            patch("src.gui.app_dialogs.AppDialog.exec", side_effect=AssertionError("nested exec")),
        ):
            self.window.record_trajectory("robot2", create_action=True)
            dialog = self.window._recording_dialog
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.RECORDING))
            self.window.record_trajectory("robot2", create_action=True)
            self.assertIs(dialog, self.window._recording_dialog)
            dialog.accept()
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.NAMING))
            dialog.editor.setText("右臂测试轨迹")
            dialog.accept()
            self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
        matched = [action for action in self.window.actions[ActionType.TRAJECTORY]
                   if action.name == "右臂测试轨迹"]
        self.assertEqual(1, len(matched))
        self.assertEqual("robot2", matched[0].parameters["robot"])
        self.assertEqual(str(path), matched[0].parameters["file_path"])
        self.assertTrue(path.is_file())

    def test_existing_fmv_can_be_named_without_recording_again(self) -> None:
        directory = self.services.trajectory_teaching.trajectory_directory("robot2") / "recording"
        directory.mkdir(exist_ok=True)
        path = directory / "saved_R.fmv"
        path.write_text("PoinType=9@1\n", encoding="utf-8")
        with (
            patch("src.gui.controllers.main_window.choose_item",
                  side_effect=[("使用已有文件", True), ("R2", True)]),
            patch("src.gui.controllers.main_window.QFileDialog.getOpenFileName",
                  return_value=(str(path), "")),
            patch("src.gui.controllers.main_window.ask_text", return_value=("已有轨迹", True)),
            patch.object(self.window._notifications, "info"),
            patch.object(self.window, "record_trajectory") as record,
        ):
            self.window.create_trajectory_action()
        record.assert_not_called()
        matched = [action for action in self.window.actions[ActionType.TRAJECTORY]
                   if action.name == "已有轨迹"]
        self.assertEqual(1, len(matched))
        self.assertEqual(str(path.resolve()), matched[0].parameters["file_path"])

    def test_close_during_recording_start_waits_then_cancels(self) -> None:
        from threading import Event
        entered, release = Event(), Event()
        original_start = self.services.trajectory_teaching.start

        def slow_start(arm):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test did not release start")
            original_start(arm)

        with patch.object(self.services.trajectory_teaching, "start", side_effect=slow_start):
            self.window.record_trajectory("robot1")
            dialog = self.window._recording_dialog
            try:
                self.assertTrue(_wait_until(entered.is_set))
                dialog.reject()
                self.assertIs(dialog, self.window._recording_dialog)
            finally:
                release.set()
            self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
        self.assertFalse(self.services.trajectory_teaching.active)

    def test_cancel_naming_keeps_saved_file_without_action(self) -> None:
        from src.gui.controllers.trajectory_dialog import RecordingPhase
        before = len(self.window.actions[ActionType.TRAJECTORY])
        self.window.record_trajectory("robot1", create_action=True)
        dialog = self.window._recording_dialog
        self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.RECORDING))
        dialog.accept()
        self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.NAMING))
        path = Path(dialog.saved_path)
        dialog.reject()
        self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
        self.assertTrue(path.is_file())
        self.assertEqual(before, len(self.window.actions[ActionType.TRAJECTORY]))
        self.assertFalse(self.services.trajectory_teaching.active)

    def test_save_failure_can_be_cancelled_to_release_session(self) -> None:
        from src.gui.controllers.trajectory_dialog import RecordingPhase
        with patch.object(self.services.trajectory_teaching, "stop_and_save",
                          side_effect=RuntimeError("save probe")):
            self.window.record_trajectory("robot1")
            dialog = self.window._recording_dialog
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.RECORDING))
            dialog.accept()
            self.assertTrue(_wait_until(lambda: dialog.phase is RecordingPhase.ERROR))
            self.assertTrue(self.services.trajectory_teaching.active)
            dialog.reject()
            self.assertTrue(_wait_until(lambda: self.window._recording_dialog is None))
        self.assertFalse(self.services.trajectory_teaching.active)


def test_remote_runs_pause_polling_until_the_last_task_exits():
    qt = QApplication.instance() or QApplication([])
    defaults = ApplicationSettings.defaults()
    settings = replace(defaults, server=replace(defaults.server, max_concurrent_tasks=2))
    services = create_application_services(settings, simulation=True)
    profile = services.composition.robot_profile_id
    task = WorkflowDocument.from_entries(
        workflow_id="remote", name="remote", revision=0, robot_profile_id=profile,
        entries=[SequenceItem("step", ActionDefinition(
            "delay", "delay", ActionType.WAIT, {"wait_seconds": 30}, profile,
        ))],
        allow_remote=True,
    )
    services.composition.save_workflow("remote", task, origin="test")
    window = MainWindow(services, ThemeController(qt, ThemeMode.SYSTEM))
    panel = window.workflow_view.control_panel
    tasks = services.saved_tasks
    try:
        assert _wait_until(lambda: window.robot_pose_cache["robot1"] is not None)
        assert window.pose_timer.isActive()
        first = tasks.run_task("remote", TaskRequestContext("owner", "one", "tcp"))
        assert _wait_until(lambda: not window.pose_timer.isActive() and panel.pause_btn.isEnabled())
        tasks.control_run(first["run_id"], "owner", "pause")
        assert _wait_until(lambda: "继续" in panel.pause_btn.toolTip())
        assert not window.pose_timer.isActive()
        tasks.control_run(first["run_id"], "owner", "resume")
        second = tasks.run_task("remote", TaskRequestContext("owner", "two", "websocket"))
        assert _wait_until(lambda: not panel.pause_btn.isEnabled())
        assert panel.stop_btn.isEnabled()
        tasks.cancel_run(first["run_id"], "owner")
        assert _wait_until(lambda: panel.pause_btn.isEnabled())
        assert not window.pose_timer.isActive()
        assert services.execution.snapshot().active_run_ids == (second["run_id"],)
        with patch.object(services.robot_query, "try_read_state", return_value=None) as read:
            window.refresh_arm_poses()
            read.assert_not_called()
            tasks.cancel_run(second["run_id"], "owner")
            assert _wait_until(lambda: window.pose_timer.isActive() and read.call_count >= 2)
        assert not panel.stop_btn.isEnabled()
        assert window.workflow_view.sequence_list.entry_count() == 0
    finally:
        if services.execution.snapshot().active:
            services.execution.cancel()
        if services.execution.snapshot().run_id is not None:
            services.execution.wait(3)
        _dispose_window(window)
        asyncio.run(services.llm.close())
        services.external_localization.close()
        services.devices.shutdown_all()


class GuiSpeechStartupSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_speech_startup_wait_is_asynchronous_and_signal_driven(self) -> None:
        services = create_application_services(
            ApplicationSettings.defaults(),
            simulation=True,
        )
        window = None
        try:
            with patch.object(
                AIAssistantWidget,
                "start_voice_speech_runtime_if_configured",
                return_value=True,
            ):
                window = MainWindow(
                    services,
                    ThemeController(self.application, ThemeMode.SYSTEM),
                )
                self.assertTrue(
                    _wait_until(
                        lambda: window.startup_state
                        is GuiStartupState.WAITING_FOR_SPEECH
                    )
                )
                window.ai_assistant_view.speech_runtime_startup_finished.emit(
                    True
                )
                self.assertTrue(
                    _wait_until(
                        lambda: window.startup_state is GuiStartupState.READY
                    )
                )
        finally:
            if window is not None:
                _dispose_window(window)
            services.external_localization.close()
            self.assertEqual({}, services.devices.shutdown_all())

    def test_speech_wait_timeout_starts_hardware_and_reports_progress(self) -> None:
        settings = ApplicationSettings.defaults()
        settings = replace(
            settings,
            voice=replace(
                settings.voice,
                voice_input_enabled=True,
                voice_speech_startup_wait_timeout_s=0.02,
            ),
        )
        services = create_application_services(settings, simulation=True)
        window = None
        progress_messages: list[str] = []
        try:
            with patch.object(
                AIAssistantWidget,
                "start_voice_speech_runtime_if_configured",
                return_value=True,
            ):
                window = MainWindow(
                    services,
                    ThemeController(self.application, ThemeMode.SYSTEM),
                )
                window.startup_progress_changed.connect(
                    lambda _percent, message, _detail: progress_messages.append(message)
                )

                self.assertTrue(
                    _wait_until(
                        lambda: window.startup_state is GuiStartupState.READY
                    )
                )
            self.assertTrue(
                any("后台加载" in message for message in progress_messages)
            )
        finally:
            if window is not None:
                _dispose_window(window)
            services.external_localization.close()
            self.assertEqual({}, services.devices.shutdown_all())

    def test_hardware_initialization_after_speech_does_not_block_gui(self) -> None:
        services = create_application_services(
            ApplicationSettings.defaults(),
            simulation=True,
        )
        window = None
        initialization_started = Event()
        release_initialization = Event()
        gui_heartbeat = Event()
        original_initialize = services.devices.initialize

        def blocking_initialize(device_id: str):
            if device_id == ROBOT_SYSTEM:
                initialization_started.set()
                release_initialization.wait(timeout=1.0)
            return original_initialize(device_id)

        try:
            with (
                patch.object(
                    AIAssistantWidget,
                    "start_voice_speech_runtime_if_configured",
                    return_value=True,
                ),
                patch.object(
                    services.devices,
                    "initialize",
                    side_effect=blocking_initialize,
                ),
            ):
                window = MainWindow(
                    services,
                    ThemeController(self.application, ThemeMode.SYSTEM),
                )
                self.assertTrue(
                    _wait_until(
                        lambda: window.startup_state
                        is GuiStartupState.WAITING_FOR_SPEECH
                    )
                )
                window.ai_assistant_view.speech_runtime_startup_finished.emit(
                    True
                )
                self.assertTrue(_wait_until(initialization_started.is_set))
                QTimer.singleShot(10, gui_heartbeat.set)
                self.assertTrue(
                    _wait_until(gui_heartbeat.is_set, timeout_seconds=0.2)
                )
                release_initialization.set()
                self.assertTrue(
                    _wait_until(
                        lambda: window.startup_state is GuiStartupState.READY
                    )
                )
        finally:
            release_initialization.set()
            if window is not None:
                _dispose_window(window)
            services.external_localization.close()
            self.assertEqual({}, services.devices.shutdown_all())


class StartupProgressCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_progress_is_monotonic_and_failure_exposes_exit_action(self) -> None:
        card = StartupProgressCard()
        card.set_progress(40, "正在初始化机械臂...", "robot-system")
        card.set_progress(20, "迟到的旧进度", "ignored")

        self.assertEqual(40, card.progress_bar.value())
        self.assertEqual("40%", card.percent_label.text())
        card.mark_failed("测试失败")
        self.assertFalse(card.exit_button.isHidden())
        card.close()

    def test_startup_card_displays_the_application_logo(self) -> None:
        card = StartupProgressCard()

        logo = card.logo_label.pixmap()

        self.assertIsNotNone(logo)
        assert logo is not None
        self.assertFalse(logo.isNull())
        self.assertEqual(f"{APPLICATION_NAME} Logo", card.logo_label.accessibleName())
        self.assertEqual(APPLICATION_NAME, card.title_label.text())
        card.close()

    def test_progress_updates_keep_normal_card_height_stable(self) -> None:
        card = StartupProgressCard()
        card.show()
        QApplication.processEvents()
        normal_height = card.height()

        card.set_progress(40, "正在初始化机械臂...", "robot-system")
        QApplication.processEvents()
        self.assertEqual(normal_height, card.height())

        card.set_progress(54, "正在连接机械臂...", "")
        QApplication.processEvents()

        self.assertEqual("", card.detail_label.text())
        self.assertFalse(card.detail_label.isHidden())
        self.assertEqual(normal_height, card.height())

        card.set_progress(
            66,
            "正在连接移动底盘...",
            "设备初始化切换时复用稳定的详情区域",
        )
        QApplication.processEvents()
        self.assertEqual(normal_height, card.height())

        card.mark_failed("设备连接失败")
        QApplication.processEvents()
        self.assertFalse(card.detail_label.isHidden())
        self.assertGreater(card.height(), normal_height)
        card.close()


if __name__ == "__main__":
    unittest.main()
