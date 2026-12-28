from __future__ import annotations

import unittest
from typing import ClassVar
from weakref import ref

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from src.application import WorkflowCompiler
from src.devices import StopMode
from src.domain.models import ActionDefinition, ActionType, ParallelBlock, SequenceItem
from src.gui.icons import ACTION_TYPE_ICONS, IconName, themed_icon
from src.gui.theme import ThemeController, ThemeMode
from src.gui.toolbars import icon_foreground
from src.gui.views.action_tree import ACTION_LIBRARY_CATEGORIES
from src.gui.views.workflow import (
    ActionLibraryView,
    TaskLibraryView,
    WorkflowEditorView,
)


class GuiToolbarTests(unittest.TestCase):
    application: ClassVar[QApplication]

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_every_declared_svg_icon_is_available_from_qt_resources(self) -> None:
        owner = QWidget()

        for icon_name in IconName:
            with self.subTest(icon=icon_name.value):
                self.assertFalse(themed_icon(owner, icon_name).isNull())

    def test_action_categories_use_distinct_semantic_svg_icons(self) -> None:
        owner = QWidget()
        self.assertEqual(set(ActionType), set(ACTION_TYPE_ICONS))
        self.assertEqual(len(ACTION_TYPE_ICONS), len(set(ACTION_TYPE_ICONS.values())))
        for action_type, icon_name in ACTION_TYPE_ICONS.items():
            with self.subTest(action_type=action_type.value):
                self.assertNotEqual(IconName.ACTIONS, icon_name)
                self.assertFalse(themed_icon(owner, icon_name).isNull())

    def test_task_library_actions_are_icon_only_header_commands(self) -> None:
        view = TaskLibraryView()
        opened: list[bool] = []
        inserted: list[bool] = []
        view.task_open_requested.connect(lambda: opened.append(True))
        view.task_insert_requested.connect(lambda: inserted.append(True))

        self.assertEqual("", view.open_button.text())
        self.assertEqual("", view.insert_button.text())
        self.assertFalse(view.open_button.icon().isNull())
        self.assertFalse(view.insert_button.icon().isNull())
        self.assertEqual("打开选中任务", view.open_button.toolTip())
        view.open_button.click()
        view.insert_button.click()

        self.assertEqual([True], opened)
        self.assertEqual([True], inserted)

    def test_action_library_commands_are_icon_only_and_camera_state_is_visible(self) -> None:
        view = ActionLibraryView()

        self.assertEqual(7, view.action_tree.topLevelItemCount())
        self.assertIsNone(view.current_category_type())
        self.assertEqual("基础动作", view.header.title_label.text())
        self.assertFalse(view.edit_button.isEnabled())
        self.assertFalse(view.delete_button.isEnabled())
        view.resize(360, 640)
        view.show()
        QApplication.processEvents()

        for button in (
            view.create_button,
            view.edit_button,
            view.delete_button,
            view.camera_test_button,
        ):
            self.assertEqual("", button.text())
            self.assertFalse(button.icon().isNull())

        view.set_camera_test_running(True)

        self.assertFalse(view.camera_test_button.isEnabled())
        self.assertEqual("正在重新检测相机", view.camera_test_button.toolTip())
        view.close()

    def test_action_library_context_menu_exposes_item_operations(self) -> None:
        view = ActionLibraryView()
        action = ActionDefinition(
            id="action-1",
            name="测试动作",
            type=ActionType.MOVE,
            parameters={},
        )
        view.render_actions([action])
        view.reveal_action(action.id)
        inserted: list[ActionDefinition] = []
        edited: list[bool] = []
        deleted: list[bool] = []
        view.action_insert_requested.connect(inserted.append)
        view.edit_requested.connect(lambda: edited.append(True))
        view.delete_requested.connect(lambda: deleted.append(True))

        menu = view._create_action_context_menu(action)
        actions = [entry for entry in menu.actions() if not entry.isSeparator()]

        self.assertEqual(
            ["插入到画布", "修改动作", "删除动作"],
            [entry.text() for entry in actions],
        )
        self.assertTrue(all(not entry.icon().isNull() for entry in actions))
        for entry in actions:
            entry.trigger()
        self.assertEqual([action], inserted)
        self.assertEqual([True], edited)
        self.assertEqual([True], deleted)

    def test_toolbar_creation_always_offers_the_library_categories(self) -> None:
        view = WorkflowEditorView()
        view.resize(480, 540)
        view.show()
        self.addCleanup(view.close)
        QApplication.processEvents()
        requested: list[ActionType] = []
        view.create_action_requested.connect(requested.append)
        button = view.control_panel.create_action_btn
        menu = view.create_action_menu
        self.assertEqual(
            [title for _, title in ACTION_LIBRARY_CATEGORIES],
            [action.text() for action in menu.actions()],
        )
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertTrue(menu.isVisible())
        for stop in (view.control_panel.quick_stop_btn, view.control_panel.emergency_stop_btn):
            stop_rect = stop.rect().translated(stop.mapToGlobal(stop.rect().topLeft()))
            self.assertFalse(menu.geometry().intersects(stop_rect))
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        self.assertFalse(menu.isVisible())
        self.assertEqual([], requested)
        for command in menu.actions():
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            self.assertTrue(menu.isVisible())
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(command).center())
            self.assertFalse(menu.isVisible())
        self.assertEqual([category for category, _ in ACTION_LIBRARY_CATEGORIES], requested)
        self.assertEqual(0, view.sequence_list.entry_count())

    def test_parallel_button_follows_editable_contiguous_selection(self) -> None:
        view = WorkflowEditorView()
        view.resize(640, 700)
        view.show()
        self.addCleanup(view.close)
        canvas = view.sequence_list
        button = view.control_panel.parallel_btn
        self.assertFalse(button.isEnabled())
        wait = ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 1.0})
        canvas.render_entries([SequenceItem(str(i), wait) for i in range(9)])
        QApplication.processEvents()
        for rows, enabled in (
            ((0,), False),
            ((0, 2), False),
            (tuple(range(8)), True),
            (tuple(range(9)), False),
        ):
            canvas.set_selected_entry_rows(rows)
            self.assertEqual(enabled, button.isEnabled(), rows)
            menu = canvas._create_context_menu()
            assert menu is not None
            self.assertEqual(enabled, "创建并行" in [action.text() for action in menu.actions()])

        canvas.set_selected_entry_rows((1, 2))
        self.assertTrue(button.isEnabled())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertFalse(button.isEnabled())
        block = canvas.get_entries()[1]
        self.assertIsInstance(block, ParallelBlock)
        self.assertEqual(["1", "2"], [branch.items[0].uuid for branch in block.branches])
        view.control_panel.undo_btn.click()
        self.assertEqual(9, canvas.entry_count())
        view.control_panel.redo_btn.click()
        self.assertEqual(8, canvas.entry_count())
        canvas.set_selected_entry_rows((0, 1))
        self.assertTrue(button.isEnabled())
        document = canvas.document(workflow_id="buttons", name="按钮测试", revision=0)
        canvas.begin_execution(WorkflowCompiler().compile(document))
        self.assertFalse(button.isEnabled())
        canvas.finish_execution()
        self.assertTrue(button.isEnabled())

    def test_editor_forwards_distinct_stop_requests_and_releases_closed_view(self) -> None:
        view = WorkflowEditorView()
        modes: list[StopMode] = []
        view.safety_stop_requested.connect(modes.append)
        view.control_panel.quick_stop_btn.click()
        view.control_panel.emergency_stop_btn.click()
        self.assertEqual([StopMode.QUICK, StopMode.EMERGENCY], modes)
        view.close()
        closed = ref(view)
        del view
        self.assertIsNone(closed())

    def test_workflow_commands_are_above_canvas_and_keep_semantic_actions(self) -> None:
        view = WorkflowEditorView()
        saved: list[bool] = []
        cleared: list[bool] = []
        view.save_requested.connect(lambda: saved.append(True))
        view.clear_requested.connect(lambda: cleared.append(True))
        view.resize(900, 700)
        view.show()
        QApplication.processEvents()
        controls = view.control_panel
        self.assertEqual(
            "workflowBreadcrumb",
            view.sequence_list.root_scope_button.objectName(),
        )

        self.assertLess(controls.geometry().top(), view.sequence_list.geometry().top())
        self.assertEqual(14, controls.edit_command_row.count())
        self.assertEqual(6, controls.execution_command_row.count())
        for button in (
            controls.save_btn,
            controls.create_action_btn,
            controls.undo_btn,
            controls.redo_btn,
            controls.fit_btn,
            controls.reset_zoom_btn,
            controls.parallel_btn,
            controls.clear_btn,
            controls.start_btn,
            controls.pause_btn,
            controls.stop_btn,
            controls.quick_stop_btn,
            controls.emergency_stop_btn,
        ):
            self.assertEqual("", button.text())
            self.assertFalse(button.icon().isNull())

        self.assertEqual("另存为流程 (Ctrl+S)", controls.save_btn.toolTip())
        self.assertEqual("新建基础动作", controls.create_action_btn.accessibleName())
        self.assertEqual("新建基础动作", controls.create_action_btn.toolTip())
        self.assertEqual(IconName.ACTIONS, controls.create_action_btn.icon_name)
        create_index = controls.edit_command_row.indexOf(controls.create_action_btn)
        self.assertEqual(
            IconName.EDIT, controls.edit_command_row.itemAt(create_index + 1).widget().icon_name,
        )
        self.assertEqual("清空画布", controls.clear_btn.toolTip())
        self.assertEqual("画布适合内容", controls.fit_btn.toolTip())
        self.assertEqual("恢复 100% 缩放", controls.reset_zoom_btn.toolTip())
        self.assertEqual("创建并行", controls.parallel_btn.accessibleName())
        self.assertIn("Shift", controls.parallel_btn.toolTip())
        index = controls.edit_command_row.indexOf(controls.parallel_btn)
        self.assertEqual(IconName.LOOP, controls.edit_command_row.itemAt(index - 1).widget().icon_name)
        controls.save_btn.click()
        controls.clear_btn.click()
        self.assertEqual([True], saved)
        self.assertEqual([True], cleared)

        execution_buttons = (
            controls.start_btn,
            controls.pause_btn,
            controls.stop_btn,
            controls.quick_stop_btn,
            controls.emergency_stop_btn,
        )
        for button in execution_buttons:
            self.assertEqual((44, 44), (button.width(), button.height()))
            self.assertEqual((20, 20), (button.iconSize().width(), button.iconSize().height()))

        view.render_execution_controls("恢复执行", True, True)

        self.assertEqual(IconName.PLAY, controls.pause_btn.icon_name)
        self.assertEqual("恢复执行", controls.pause_btn.toolTip())
        self.assertTrue(controls.pause_btn.isEnabled())
        self.assertTrue(controls.stop_btn.isEnabled())
        view.close()

    def test_disabled_stop_icon_uses_the_light_theme_disabled_foreground(self) -> None:
        original_palette = QApplication.palette()
        original_stylesheet = self.application.styleSheet()
        try:
            ThemeController(self.application, ThemeMode.LIGHT)
            view = WorkflowEditorView()
            view.render_execution_controls("暂停执行", True, False)
            stop_button = view.control_panel.stop_btn

            self.assertFalse(stop_button.isEnabled())
            self.assertEqual(
                stop_button.palette().color(
                    QPalette.ColorGroup.Disabled,
                    QPalette.ColorRole.ButtonText,
                ),
                icon_foreground(stop_button),
            )
            self.assertNotEqual(QColor("#ffffff"), icon_foreground(stop_button))
            view.close()
        finally:
            QApplication.setPalette(original_palette)
            self.application.setStyleSheet(original_stylesheet)
            QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
