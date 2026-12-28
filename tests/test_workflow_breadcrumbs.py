"""Integration tests for the path bar, editor state and viewport restoration."""

from __future__ import annotations

import unittest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolButton

from src.application import WorkflowCompiler
from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceItem,
    SubworkflowBlock,
)
from src.domain.workflow import WorkflowDocument
from src.gui.views.workflow_canvas import WorkflowCanvasWidget


def _step(uid: str) -> SequenceItem:
    return SequenceItem(uid, ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 1}))


def _task() -> SubworkflowBlock:
    leaf = SubworkflowBlock("leaf", "取管", [_step("inside")])
    fork = ParallelBlock(
        "fork",
        [
            ParallelBranch("left", [_step("left-step")]),
            ParallelBranch("right", [leaf], name="右臂夹取"),
        ],
    )
    return SubworkflowBlock("task", "离心管取放", [LoopBlock("loop", [fork], 10)])


class WorkflowBreadcrumbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.canvas = WorkflowCanvasWidget()
        self.canvas.resize(920, 600)
        self.bar = self.canvas.breadcrumb
        self.view = self.canvas.view
        self.canvas.render_entries([_task()])
        self.canvas.show()
        self.canvas.activateWindow()
        self.addCleanup(self.canvas.close)
        self.app.processEvents()

    def _click(self, button: QToolButton) -> None:
        self.assertTrue(button.isVisible())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.app.processEvents()

    def _ancestors(self) -> list[QToolButton]:
        return sorted(
            (
                button
                for button in self.bar.findChildren(QToolButton)
                if button.isVisible()
                and button not in (self.bar.back_button, self.bar.overflow_button)
            ),
            key=lambda button: button.x(),
        )

    def test_jump_from_nested_snapshot_to_any_ancestor_only_changes_the_view(self) -> None:
        self.assertFalse(self.bar.isVisible())
        self.assertFalse(self.bar.back_action.isEnabled())
        before = self.canvas.get_entries()
        changes = []
        self.canvas.sequence_changed.connect(lambda: changes.append(True))
        self.assertTrue(self.canvas.enter_subworkflow("leaf"))
        self.app.processEvents()
        self.assertEqual(
            ["主流程", "离心管取放", "循环体 × 10", "右臂夹取"],
            [button.text() for button in self._ancestors()],
        )
        self.assertEqual("取管", self.bar.current.text())
        self.assertEqual("取管", self.canvas.current_scope_name)
        self.assertFalse(self.bar.overflow_button.isVisible())
        self.assertFalse(self.canvas.go_to_scope(-1))
        self.assertFalse(self.canvas.go_to_scope(4))
        self.assertFalse(self.canvas.go_to_scope(50))
        self._click(self._ancestors()[2])
        self.assertEqual("循环体 × 10", self.bar.current.text())
        self.assertIsNone(self.canvas.current_scope_name)
        self.assertEqual(("fork",), self.canvas.selected_entry_ids())
        self.assertEqual(_task().items[0].items, self.canvas.current_scope_entries())
        self._click(self.bar.root_button)
        self.assertEqual(("task",), self.canvas.selected_entry_ids())
        self.assertFalse(self.bar.isVisible())
        self.assertFalse(self.bar.back_action.isEnabled())
        self.assertEqual(before, self.canvas.get_entries())
        self.assertEqual([], changes)
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_alt_left_and_back_button_each_return_one_visual_level(self) -> None:
        self.canvas.enter_subworkflow("leaf")
        self.app.processEvents()
        self.assertTrue(self.bar.back_action.isEnabled())
        self._click(self.bar.back_button)
        self.assertEqual("右臂夹取", self.bar.current.text())
        self.assertEqual(("leaf",), self.canvas.selected_entry_ids())
        self.assertIsNone(self.canvas.current_scope_name)
        for name, selected in (("循环体 × 10", "fork"), ("离心管取放", "loop"), (None, "task")):
            QTest.keyClick(self.view.viewport(), Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
            self.app.processEvents()
            self.assertEqual(name, self.bar.current.text() if self.bar.isVisible() else None)
            self.assertEqual((selected,), self.canvas.selected_entry_ids())
        self.assertTrue(self.view.hasFocus())

    def test_zoom_and_both_scrollbars_are_restored_per_path_then_cleared_for_new_tasks(
        self,
    ) -> None:
        self.canvas.resize(420, 350)
        task = _task()
        task.items[0:0] = [_step(f"inner-{i}") for i in range(10)]
        self.canvas.render_entries([*[_step(f"outer-{i}") for i in range(12)], task, _step("last")])
        self.app.processEvents()
        self.view.scale(1.6, 1.6)
        self.view.centerOn(self.canvas._node_items["task"])
        self.app.processEvents()
        root = self.view.viewport_state()
        self.assertGreater(root.horizontal, 0)
        self.assertGreater(root.vertical, 0)
        self.canvas.enter_subworkflow("task")
        self.app.processEvents()
        self.view.scale(1.35, 1.35)
        self.view.horizontalScrollBar().setValue(45)
        self.view.verticalScrollBar().setValue(345)
        child = self.view.viewport_state()
        self.assertNotEqual(root, child)
        self._click(self.bar.root_button)
        self.assertEqual(root, self.view.viewport_state())
        self.canvas.enter_subworkflow("task")
        self.app.processEvents()
        self.assertEqual(child, self.view.viewport_state())
        self._click(self.bar.root_button)
        self.canvas.render_entries([task])
        self.canvas.enter_subworkflow("task")
        self.app.processEvents()
        self.assertEqual(1.0, self.canvas.display_scale())
        self.assertEqual(0, self.view.verticalScrollBar().value())

    def test_jump_to_unvisited_ancestor_reveals_only_the_return_card(self) -> None:
        task = _task()
        task.items[0:0] = [_step(f"before-{i}") for i in range(25)]
        self.canvas.render_entries([task])
        self.canvas.enter_subworkflow("leaf")
        self.app.processEvents()
        self._click(self._ancestors()[1])
        self.assertEqual(("loop",), self.canvas.selected_entry_ids())
        node = self.canvas._node_items["loop"]
        visible = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
        self.assertTrue(visible.contains(node.navigation_rect()))
        self.assertGreater(self.view.verticalScrollBar().value(), 0)

    def test_narrow_bar_keeps_root_and_current_and_reveals_hidden_names_in_order(self) -> None:
        self.canvas.resize(248, 500)
        self.canvas.enter_subworkflow("leaf")
        self.app.processEvents()
        self.assertEqual(248, self.canvas.width())
        self.assertTrue(self.bar.root_button.isVisible())
        self.assertEqual("取管", self.bar.current.text())
        self._click(self.bar.overflow_button)
        menu = self.bar.menu
        self.assertTrue(menu.isVisible())
        actions = menu.actions()
        self.assertGreaterEqual(len(actions), 2)
        for level, action in enumerate(actions, 1):
            self.assertEqual(level, action.data())
            self.assertIn(("离心管取放", "循环体 × 10", "右臂夹取")[level - 1], action.text())
        QTest.mouseClick(
            menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(actions[1]).center()
        )
        self.app.processEvents()
        self.assertFalse(menu.isVisible())
        self.assertEqual("当前位置：循环体 × 10", self.bar.current.accessibleName())
        self.assertEqual(("fork",), self.canvas.selected_entry_ids())
        self.canvas.resize(920, 500)
        self.app.processEvents()
        self.assertEqual("循环体 × 10", self.bar.current.text())
        self.assertFalse(self.bar.overflow_button.isVisible())
        self.assertEqual(["主流程", "离心管取放"], [b.text() for b in self._ancestors()])

    def test_same_labels_and_local_branch_ids_still_select_the_exact_ancestor(self) -> None:
        inner = ParallelBlock(
            "inner",
            [
                ParallelBranch("left", [_step("c")]),
                ParallelBranch("right", [_step("d")]),
            ],
        )
        outer = ParallelBlock(
            "outer",
            [
                ParallelBranch("left", [_step("a")]),
                ParallelBranch("right", [inner]),
            ],
        )
        self.canvas.render_entries([outer])
        self.assertTrue(self.canvas.enter_parallel_branch("inner", "right"))
        self.app.processEvents()
        self.assertEqual("并行分支 2", self.bar.current.text())
        self.assertEqual("并行分支 2", self._ancestors()[1].text())
        self.assertEqual([_step("d")], self.canvas.current_scope_entries())
        self._click(self._ancestors()[1])
        self.assertEqual([inner], self.canvas.current_scope_entries())
        self.assertEqual(("inner",), self.canvas.selected_entry_ids())
        self.canvas.insert_entry(_step("inserted"))
        self.assertEqual([inner, _step("inserted")], self.canvas.get_entries()[0].branches[1].items)
        self.canvas.undo()
        self.assertEqual([outer], self.canvas.get_entries())
        self.canvas.redo()
        self.assertEqual([inner, _step("inserted")], self.canvas.current_scope_entries())
        self._click(self.bar.back_button)
        self.assertEqual(("outer",), self.canvas.selected_entry_ids())

    def test_undo_of_inserted_scope_closes_its_open_menu_and_removes_stale_links(self) -> None:
        self.canvas.resize(250, 450)
        self.canvas.render_entries([_step("before")])
        self.canvas.insert_entry(_task())
        self.canvas.enter_subworkflow("leaf")
        self.app.processEvents()
        self._click(self.bar.overflow_button)
        self.assertTrue(self.bar.menu.isVisible())
        self.canvas.undo()
        self.app.processEvents()
        self.assertFalse(self.bar.menu.isVisible())
        self.assertFalse(self.bar.isVisible())
        self.assertFalse(self.bar.back_action.isEnabled())
        self.assertEqual([_step("before")], self.canvas.current_scope_entries())
        self.canvas.redo()
        self.assertEqual([_step("before"), _task()], self.canvas.current_scope_entries())
        self.assertFalse(self.bar.isVisible())

    def test_long_names_do_not_expand_the_canvas_and_preserve_the_full_name(self) -> None:
        name = "检测 & 复核 <样本> " + "离心管移液" * 15 + " #7"
        task = SubworkflowBlock("task", name, [_step("check")])
        self.canvas.resize(320, 440)
        self.canvas.render_entries([task])
        self.canvas.enter_subworkflow("task")
        self.app.processEvents()
        self.assertEqual(320, self.canvas.width())
        self.assertIn("…", self.bar.current.text())
        self.assertIn(name, self.bar.current.toolTip())
        self.assertEqual(name, self.canvas.current_scope_name)
        self.assertFalse(self.bar.overflow_button.isVisible())
        self.assertEqual(Qt.TextFormat.PlainText, self.bar.current.textFormat())
        self.assertLessEqual(
            self.bar.current.fontMetrics().horizontalAdvance(self.bar.current.text()),
            self.bar.current.width() - self.bar.current.indent(),
        )

    def test_execution_status_refresh_preserves_inspection_location_and_read_only_mode(
        self,
    ) -> None:
        task = _task()
        compiled = WorkflowCompiler().compile(
            WorkflowDocument.from_entries(
                workflow_id="nav",
                name="导航",
                revision=1,
                entries=(task,),
            )
        )
        self.canvas.begin_execution(compiled)
        self.canvas.enter_subworkflow("leaf")
        self.app.processEvents()
        self._click(self.bar.back_button)
        self.canvas.update_parallel_branch_state("fork", "right", "started")
        self.canvas.update_loop_progress("loop", 2)
        self.assertEqual("右臂夹取", self.bar.current.text())
        self.assertEqual(("leaf",), self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas.delete_selected())
        self._click(self.bar.root_button)
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        self.assertFalse(self.bar.isVisible())
        self.canvas.finish_execution()
        [rendered] = self.canvas.get_entries()
        self.assertEqual(2, rendered.items[0].current_iteration)
        self.assertEqual(task.to_dict(), rendered.to_dict())

    def test_return_at_double_zoom_does_not_pan_when_scrollbars_reappear(self) -> None:
        self.canvas.render_entries([*[_step(str(i)) for i in range(20)], _task(), _step("last")])
        for width in (300, 600):
            with self.subTest(width=width):
                self.canvas.resize(width, 400)
                self.view.reset_zoom()
                self.view.scale(2, 2)
                self.app.processEvents()
                self.view.centerOn(self.canvas._node_items["task"])
                before = self.view.viewport_state()
                self.canvas.enter_subworkflow("task")
                self.view.reset_zoom()
                self.app.processEvents()
                self._click(self.bar.root_button)
                self.assertEqual(before, self.view.viewport_state())

    def test_changing_font_size_keeps_current_location_visible_at_minimum_width(self) -> None:
        self.canvas.resize(240, 440)
        self.canvas.enter_subworkflow("leaf")
        for size in (12, 20, 28, 14):
            with self.subTest(size=size):
                self.bar.setStyleSheet(f"* {{ font-size: {size}px; }}")
                self.app.processEvents()
                self.assertEqual(240, self.canvas.width())
                self.assertTrue(self.bar.root_button.isVisible())
                self.assertTrue(self.bar.overflow_button.isVisible())
                self.assertTrue(self.bar.current.text())
                self.assertIn("右臂夹取 › 取管", self.bar.current.toolTip())
                self.assertLessEqual(self.bar.current.geometry().right(), self.bar.rect().right())
