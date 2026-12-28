"""Mouse-level regressions for siblings painted inside a single graphics item."""

from __future__ import annotations

import unittest

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

from src.domain.models import ActionDefinition, ActionType, LoopBlock, ParallelBlock, ParallelBranch, SequenceItem
from src.gui.views.workflow import WorkflowEditorView
from src.gui.views.workflow_canvas import InsertionTarget

_LEFT = Qt.MouseButton.LeftButton
_SHIFT = Qt.KeyboardModifier.ShiftModifier


def _item(uid: str) -> SequenceItem:
    # Several nodes deliberately reference the same library action.
    return SequenceItem(uid, ActionDefinition("test2", "test2", ActionType.WAIT, {"wait_seconds": 1}))


def _fork() -> ParallelBlock:
    return ParallelBlock("fork", [
        ParallelBranch("left", [LoopBlock("loop", [_item(uid) for uid in "abcd"], 3)]),
        ParallelBranch("right", [_item(uid) for uid in "xyz"]),
    ])


class CanvasSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.editor = WorkflowEditorView()
        self.editor.resize(980, 870)
        self.editor.show()
        self.addCleanup(self.editor.close)
        self.canvas = self.editor.sequence_list
        self.view = self.canvas.view
        self.viewport = self.view.viewport()
        self.canvas.render_entries([_fork()])
        self.app.processEvents()
        self.canvas.fit_workflow()
        self.app.processEvents()

    def _point(self, uid: str, *, outside: bool = False) -> QPoint:
        node = self.canvas._node_items["fork"]
        header = node._layout.cards[uid].header
        point = header.topLeft() - QPointF(6, 6) if outside else header.center()
        return self.view.mapFromScene(node.mapToScene(point))

    def _click(self, uid: str, *, shift: bool = False) -> None:
        modifiers = _SHIFT if shift else Qt.KeyboardModifier.NoModifier
        QTest.mouseClick(self.viewport, _LEFT, modifiers, self._point(uid))

    def _drag(self, start: QPoint, end: QPoint, *, shift: bool = False) -> None:
        modifiers = _SHIFT if shift else Qt.KeyboardModifier.NoModifier
        QTest.mousePress(self.viewport, _LEFT, modifiers, start)
        QTest.mouseMove(self.viewport, end)
        QTest.mouseRelease(self.viewport, _LEFT, modifiers, end)
        self.app.processEvents()

    def test_shift_toggles_siblings_without_selecting_parents_or_other_branches(self) -> None:
        self._click("c")
        self._click("b", shift=True)
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.assertTrue(self.editor.control_panel.parallel_btn.isEnabled())
        for uid in ("loop", "fork", "x"):
            self._click(uid, shift=True)
            self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.assertIsNone(self.canvas.selected_execution_start_node_id())
        self._click("c", shift=True)
        self.assertEqual("b", self.canvas.current_entry().uuid)
        self._click("b", shift=True)
        self.assertFalse(self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas.delete_selected())
        self.assertEqual([_fork()], self.canvas.get_entries())

    def test_box_inside_each_lane_makes_real_child_selections(self) -> None:
        for a, b in (("a", "b"), ("y", "z")):
            with self.subTest(first=a):
                self._drag(self._point(a, outside=True), self._point(b))
                self.assertEqual((a, b), self.canvas.selected_entry_ids())
                self.assertTrue(self.editor.control_panel.parallel_btn.isEnabled())
                self.assertIsNone(self.canvas.selected_execution_start_node_id())
                self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_box_locks_to_first_hit_and_shift_box_extends_only_that_sequence(self) -> None:
        self._drag(self._point("b", outside=True), self._point("b"))
        self.assertEqual(("b",), self.canvas.selected_entry_ids())
        self._drag(self._point("c", outside=True), self._point("d"), shift=True)
        self.assertEqual(("b", "c", "d"), self.canvas.selected_entry_ids())
        self._drag(self._point("x", outside=True), self._point("y"), shift=True)
        self.assertEqual(("b", "c", "d"), self.canvas.selected_entry_ids())
        QTest.mousePress(self.viewport, _LEFT, pos=self._point("a", outside=True))
        QTest.mouseMove(self.viewport, self._point("b"))
        self.assertEqual(("a", "b"), self.canvas.selected_entry_ids())
        QTest.mouseMove(self.viewport, self._point("z"))
        self.assertEqual(("a", "b"), self.canvas.selected_entry_ids())
        QTest.keyClick(self.viewport, Qt.Key.Key_Escape)
        QTest.mouseRelease(self.viewport, _LEFT, pos=self._point("z"))
        self.assertFalse(self.canvas.selected_entry_ids())
        self.assertFalse(self.view._marquee.isVisible())

    def test_box_outside_loop_then_delete_never_deletes_the_parent(self) -> None:
        self._drag(QPoint(4, self._point("b").y() - 8), self._point("c"))
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        QTest.keyClick(self.viewport, Qt.Key.Key_Delete)
        expected = _fork()
        expected.branches[0].items[0].items = [_item("a"), _item("d")]
        self.assertEqual([expected], self.canvas.get_entries())
        self.assertFalse(self.canvas.delete_selected())
        self.assertEqual(1, self.canvas._undo_stack.count())
        self.canvas.undo()
        self.assertEqual([_fork()], self.canvas.get_entries())
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.canvas.redo()
        self.assertEqual([expected], self.canvas.get_entries())

    def test_right_click_on_member_preserves_selection_and_moves_together(self) -> None:
        self._click("b")
        self._click("c", shift=True)
        menu = {}

        def choose_up() -> None:
            popup = QApplication.activePopupWidget()
            if isinstance(popup, QMenu):
                menu.update({action.text(): action.isEnabled() for action in popup.actions()})
                command = next((a for a in popup.actions() if a.text() == "上移"), None)
                if command is not None and command.isEnabled():
                    QTest.mouseClick(popup, _LEFT, pos=popup.actionGeometry(command).center())
                else:
                    popup.close()

        QTimer.singleShot(0, choose_up)
        QTest.mouseClick(self.viewport, Qt.MouseButton.RightButton, pos=self._point("b"))
        if not menu:  # Offscreen Qt does not always send a native context-menu event.
            self.canvas._show_context_menu(self._point("b"))
        self.assertNotIn("编辑参数", menu)
        self.assertFalse(menu["从此节点执行"])
        self.assertTrue(menu["创建并行"])
        expected = _fork()
        expected.branches[0].items[0].items = [_item(uid) for uid in "bcad"]
        self.assertEqual([expected], self.canvas.get_entries())
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas.move_selected(-1))
        self.assertEqual(1, self.canvas._undo_stack.count())
        self.assertTrue(self.canvas.move_selected(1))
        self.assertEqual([_fork()], self.canvas.get_entries())

    def test_noncontiguous_group_can_move_but_cannot_wrap_skipped_rows(self) -> None:
        self._click("a")
        self._click("c", shift=True)
        self.assertFalse(self.editor.control_panel.parallel_btn.isEnabled())
        with self.assertRaisesRegex(ValueError, "连续"):
            self.canvas.wrap_selected_in_loop(2)
        with self.assertRaisesRegex(ValueError, "连续"):
            self.canvas.wrap_selected_in_parallel()
        self.assertTrue(self.canvas.move_selected(1))
        [fork] = self.canvas.get_entries()
        self.assertEqual(list("badc"), [item.uuid for item in fork.branches[0].items[0].items])
        self.assertTrue(self.canvas.delete_selected())
        [fork] = self.canvas.get_entries()
        self.assertEqual(list("bd"), [item.uuid for item in fork.branches[0].items[0].items])
        self.assertEqual(_fork().branches[1], fork.branches[1])

    def test_wrapping_preserves_outer_loop_and_other_branch_and_selection_on_undo(self) -> None:
        self._click("b")
        self._click("c", shift=True)
        self.editor.control_panel.parallel_btn.click()
        [fork] = self.canvas.get_entries()
        before, parallel, after = fork.branches[0].items[0].items
        self.assertEqual((_item("a"), _item("d")), (before, after))
        self.assertEqual([[_item("b")], [_item("c")]], [b.items for b in parallel.branches])
        self.assertEqual(_fork().branches[1], fork.branches[1])
        self.assertEqual((parallel.uuid,), self.canvas.selected_entry_ids())
        self.canvas.undo()
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.assertEqual([_fork()], self.canvas.get_entries())
        self._click("x")
        self._click("y", shift=True)
        self.canvas.wrap_selected_in_loop(4)
        [fork] = self.canvas.get_entries()
        loop, after = fork.branches[1].items
        self.assertEqual(4, loop.repeat_count)
        self.assertEqual([_item("x"), _item("y")], loop.items)
        self.assertEqual(_item("z"), after)
        self.assertEqual(_fork().branches[0], fork.branches[0])

    def test_drag_selected_cards_together_across_containers_is_one_edit(self) -> None:
        self._click("c")
        self._click("b", shift=True)
        fork = self.canvas._node_items["fork"]
        marker = fork.insertion_center(InsertionTarget(1, "fork", "right"))
        self._drag(self._point("b"), self.view.mapFromScene(marker))
        expected = _fork()
        expected.branches[0].items[0].items = [_item("a"), _item("d")]
        expected.branches[1].items = [_item(uid) for uid in "xbcyz"]
        self.assertEqual([expected], self.canvas.get_entries())
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.assertEqual(1, self.canvas._undo_stack.count())
        self.canvas.undo()
        self.assertEqual([_fork()], self.canvas.get_entries())
        self.assertEqual(("b", "c"), self.canvas.selected_entry_ids())
        self.canvas.redo()
        self.assertEqual([expected], self.canvas.get_entries())

    def test_drag_cannot_move_any_member_into_its_own_descendant(self) -> None:
        self.canvas.render_entries([_item("start"), _fork()])
        self.canvas.fit_workflow()
        self.canvas.set_selected_entry_rows((0, 1))
        start = self.canvas._node_items["start"].sceneBoundingRect().center()
        marker = self.canvas._node_items["fork"].insertion_center(InsertionTarget(0, "loop"))
        self._drag(self.view.mapFromScene(start), self.view.mapFromScene(marker))
        self.assertEqual([_item("start"), _fork()], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_folding_or_redo_into_folded_body_clears_hidden_selection(self) -> None:
        self._click("a")
        self._click("b", shift=True)
        self.assertTrue(self.canvas.move_selected(1))
        self.canvas.undo()
        self.canvas.toggle_container("loop")
        self.assertEqual((), self.canvas.selected_entry_ids())
        self.canvas.redo()
        self.assertEqual((), self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas.delete_selected())

    def test_select_all_stays_in_the_selected_branch_and_prevents_deleting_the_entire_branch(self) -> None:
        self._click("x")
        QTest.keyClick(self.viewport, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(("x", "y", "z"), self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas.delete_selected())
        self._click("y")
        self.assertEqual(("y",), self.canvas.selected_entry_ids())
        self.assertEqual([_fork()], self.canvas.get_entries())

    def test_box_after_zoom_tracks_showing_more_siblings_during_edge_scroll(self) -> None:
        fork = _fork()
        fork.branches[1].items = [_item(str(i)) for i in range(12)]
        self.editor.resize(680, 510)
        self.canvas.render_entries([fork])
        self.view.resetTransform()
        self.view.scale(1.15, 1.15)
        self.app.processEvents()
        self.view.centerOn(self.view.mapToScene(self._point("1")))
        first = self._point("0", outside=True)
        self.assertTrue(self.viewport.rect().contains(first))
        edge = QPoint(self._point("0").x(), self.viewport.height() - 3)
        QTest.mousePress(self.viewport, _LEFT, pos=first)
        QTest.mouseMove(self.viewport, edge)
        self.assertTrue(self.view._drag_scroll.isActive())
        for _ in range(20):
            self.view._scroll_during_drag()
        end = self._point("4")
        self.assertTrue(self.viewport.rect().contains(end))
        QTest.mouseRelease(self.viewport, _LEFT, pos=end)
        self.assertFalse(self.view._drag_scroll.isActive())
        self.assertEqual(tuple("01234"), self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_interrupted_marquee_does_not_keep_tracking_the_mouse(self) -> None:
        for interruption in ("deactivate", "ungrab", "rebuild"):
            with self.subTest(interruption=interruption):
                QTest.mousePress(self.viewport, _LEFT, pos=self._point("a", outside=True))
                QTest.mouseMove(self.viewport, self._point("b"))
                self.assertTrue(self.view._marquee.isVisible())
                if interruption == "ungrab":
                    QApplication.sendEvent(self.viewport, QEvent(QEvent.Type.UngrabMouse))
                elif interruption == "rebuild":
                    self.canvas.render_entries([_fork()])
                    self.assertFalse(self.canvas.selected_entry_ids())
                else:
                    QApplication.sendEvent(self.view, QEvent(QEvent.Type.WindowDeactivate))
                self.assertFalse(self.view._marquee.isVisible())
                self.assertFalse(self.view._drag_scroll.isActive())
                before = self.canvas.selected_entry_ids()
                QTest.mouseRelease(self.viewport, _LEFT, pos=self._point("d"))
                self.assertEqual(before, self.canvas.selected_entry_ids())
                self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_branch_band_in_a_loop_uses_local_indices_and_inserts_after_selection(self) -> None:
        outer = LoopBlock("outer", [_item("first"), _fork(), _item("last")], 2)
        self.canvas.render_entries([outer])
        self.canvas.fit_workflow()
        node = self.canvas._node_items["outer"]
        lane = node._parallels["fork"].lanes[1]
        start = self.view.mapFromScene(node.mapToScene(lane.rows[1].topLeft() - QPointF(6, 6)))
        end = self.view.mapFromScene(node.mapToScene(lane.rows[2].center()))
        self._drag(start, end)
        self.assertEqual(("y", "z"), self.canvas.selected_entry_ids())
        self.assertEqual([1, 2], self.canvas.selected_entry_rows())
        self.assertTrue(self.canvas.insert_after_selection(_item("more")))
        expected = _fork()
        expected.branches[1].items.append(_item("more"))
        self.assertEqual([_item("first"), expected, _item("last")], self.canvas.get_entries()[0].items)
        self.canvas.undo()
        self.assertEqual(("y", "z"), self.canvas.selected_entry_ids())
