from __future__ import annotations

import unittest
from unittest.mock import patch
from weakref import ref

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QPainterPath
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.application.workflow_validation import DEFAULT_MAX_PARALLEL_BRANCHES
from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceItem,
    SubworkflowBlock,
)
from src.gui.views import WorkflowCanvasWidget
from src.gui.views.workflow_canvas.items import _parallel_connector
from src.gui.views.workflow_canvas.placements import InsertionTarget
from src.gui.views.workflow_canvas.tokens import (
    LOOP_HEADER_HEIGHT,
    LOOP_SECTION_GAP,
    PARALLEL_BRANCH_GAP,
    PARALLEL_BRANCH_HEADER_HEIGHT,
    PARALLEL_BRANCH_PADDING,
    PARALLEL_BRANCH_WIDTH,
    PARALLEL_CHILD_GAP,
    PARALLEL_CHILD_HEIGHT,
    PARALLEL_FOOTER_HEIGHT,
    PARALLEL_HEADER_HEIGHT,
    PARALLEL_SECTION_GAP,
)


def _item(uid: str) -> SequenceItem:
    return SequenceItem(uid, ActionDefinition(uid, uid, ActionType.WAIT, {"wait_seconds": 0.1}))


def _parallel(uid: str = "fork") -> ParallelBlock:
    return ParallelBlock(uid, [
        ParallelBranch(uid + "-left", [_item(uid + "-a")], "左臂"),
        ParallelBranch(uid + "-right", [_item(uid + "-b")], "右臂"),
    ])


def _fork_with_loop() -> ParallelBlock:
    fork = _parallel()
    fork.branches[1].items = [LoopBlock("inner", [_item("inside")], 2), _item("after")]
    return fork


def _loop_with_fork() -> LoopBlock:
    return LoopBlock("repeat", [_parallel()], 2)


class ParallelEditingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.canvas = WorkflowCanvasWidget()
        self.canvas.resize(900, 900)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.view = self.canvas.view
        self.viewport = self.view.viewport()

    def _root_marker(self, index: int) -> QPoint:
        marker = self.canvas._insertion_items[index]
        return self.view.mapFromScene(marker.sceneBoundingRect().center())

    def _branch_point(
        self, column: int, row: int, *, marker: bool = False, uid: str = "fork",
    ) -> QPoint:
        node = self.canvas._node_items[uid]
        x = PARALLEL_BRANCH_PADDING + column * (PARALLEL_BRANCH_WIDTH + PARALLEL_BRANCH_GAP)
        y = PARALLEL_HEADER_HEIGHT + PARALLEL_SECTION_GAP + PARALLEL_BRANCH_HEADER_HEIGHT
        y += row * (PARALLEL_CHILD_HEIGHT + PARALLEL_CHILD_GAP)
        y += -PARALLEL_CHILD_GAP / 2 if marker else PARALLEL_CHILD_HEIGHT / 2
        return self.view.mapFromScene(node.mapToScene(QPointF(x + PARALLEL_BRANCH_WIDTH / 2, y)))

    def _drag(self, start: QPoint, end: QPoint) -> None:
        QTest.mousePress(self.viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.viewport, end, delay=15)
        QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=end)
        QApplication.processEvents()

    def _fork_point(self, point: QPointF) -> QPoint:
        return self.view.mapFromScene(self.canvas._node_items["fork"].mapToScene(point))

    def _repeat_point(self, point: QPointF) -> QPoint:
        return self.view.mapFromScene(self.canvas._node_items["repeat"].mapToScene(point))

    def test_fork_in_loop_shows_branches_and_opens_each_branch_by_its_label(self) -> None:
        original = _loop_with_fork()
        self.canvas.render_entries([original])
        for index, branch in enumerate(original.items[0].branches):
            # Returning from the breadcrumb changes the viewport's available height.
            QApplication.processEvents()
            node = self.canvas._node_items["repeat"]
            loop = node._loops["repeat"]
            fork = node._parallels["fork"]
            self.assertLess(loop.header.bottom(), fork.header.top())
            self.assertLess(fork.footer.bottom(), loop.footer.top())
            lane = fork.lanes[index]
            self.assertEqual(branch.items[0].uuid, node.item_uuid_at(lane.rows[0].center()))
            badge, _, _ = node._parallel_branch_label(index, branch, fork)
            self.assertIn("双击进入分支", node.tooltip_at(badge.center()))
            point = self._repeat_point(badge.center())
            self.assertIs(node, self.view.itemAt(point))
            QTest.mouseClick(self.viewport, Qt.MouseButton.LeftButton, pos=point)
            QTest.mouseDClick(self.viewport, Qt.MouseButton.LeftButton, pos=point)
            QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=point)
            self.assertEqual(branch.items, self.canvas.current_scope_entries())
            self.canvas.leave_scope()
            self.assertEqual(original.items, self.canvas.current_scope_entries())
            self.canvas.leave_scope()
            self.assertEqual([original], self.canvas.current_scope_entries())

    def test_nested_fold_preserves_inner_fold_and_fully_expanded_saved_positions(self) -> None:
        outer = LoopBlock("repeat", [_fork_with_loop()], 2)
        self.canvas.render_entries([outer, _item("tail")])
        node = self.canvas._node_items["repeat"]
        tail = self.canvas._node_items["tail"]
        initial_y = tail.scenePos().y()
        original = self.canvas.document(workflow_id="test", name="嵌套", revision=1).to_dict()
        for uid in ("inner", "fork", "repeat", "repeat", "fork"):
            self.assertTrue(self.canvas.toggle_container(uid))
            self.assertLess(tail.scenePos().y(), initial_y)
            doc = self.canvas.document(workflow_id="test", name="嵌套", revision=1)
            self.assertEqual(original, doc.to_dict())
        self.assertTrue(node._loops["inner"].collapsed)
        self.assertEqual(("repeat", "fork", "fork-right"), node.visible_path("after"))
        self.assertIsNone(node.visible_path("inside"))
        self.assertTrue(self.canvas.toggle_container("inner"))
        self.assertEqual(("repeat", "fork", "fork-right", "inner"), node.visible_path("inside"))
        self.assertEqual(initial_y, tail.scenePos().y())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_nested_plus_targets_distinguish_branch_loop_and_root(self) -> None:
        self.canvas.render_entries([_loop_with_fork()])
        QApplication.processEvents()
        node = self.canvas._node_items["repeat"]
        loop = node._loops["repeat"]
        fork = node._parallels["fork"]
        clicks = []
        self.canvas.insert_parallel_action_requested.connect(
            lambda uid, branch, i: clicks.append(InsertionTarget(i, uid, branch))
        )
        self.canvas.insert_loop_action_requested.connect(
            lambda uid, i: clicks.append(InsertionTarget(i, uid))
        )
        self.canvas.insert_action_requested.connect(lambda i: clicks.append(InsertionTarget(i)))
        for lane in fork.lanes:
            for index in (0, 1):
                point = QPointF(lane.center_x, lane.marker_y(index))
                QTest.mouseClick(self.viewport, Qt.MouseButton.LeftButton, pos=self._repeat_point(point))
        after_fork = QPointF(loop.center_x, loop.marker_y(1))
        QTest.mouseClick(self.viewport, Qt.MouseButton.LeftButton, pos=self._repeat_point(after_fork))
        QTest.mouseClick(self.viewport, Qt.MouseButton.LeftButton, pos=self._root_marker(1))
        self.assertEqual([
            InsertionTarget(0, "fork", "fork-left"), InsertionTarget(1, "fork", "fork-left"),
            InsertionTarget(0, "fork", "fork-right"), InsertionTarget(1, "fork", "fork-right"),
            InsertionTarget(1, "repeat"), InsertionTarget(1),
        ], clicks)
        self.assertTrue(self.canvas.insert_at(_item("added"), clicks[3]))
        self.assertTrue(self.canvas.insert_at(_item("tail"), clicks[4]))
        fork_entry, tail = self.canvas.get_entries()[0].items
        self.assertEqual([_item("fork-b"), _item("added")], fork_entry.branches[1].items)
        self.assertEqual(_item("tail"), tail)

    def test_drag_into_nested_branch_then_out_and_reject_ancestor_cycle(self) -> None:
        original = _loop_with_fork()
        original.items.append(_item("move"))
        self.canvas.render_entries([original])
        QApplication.processEvents()
        node = self.canvas._node_items["repeat"]
        loop = node._loops["repeat"]
        fork = node._parallels["fork"]
        lane = fork.lanes[0]
        target = self._repeat_point(QPointF(lane.center_x, lane.marker_y(1)))
        for header in (loop.header, fork.header):
            self._drag(self._repeat_point(header.center()), target)
            self.assertEqual([original], self.canvas.get_entries())
        self.assertFalse(self.canvas._move_entry("repeat", InsertionTarget(0, "fork", "fork-left")))
        self._drag(self._repeat_point(loop.child_rect(1).center()), target)
        (updated,) = self.canvas.get_entries()[0].items
        self.assertEqual([_item("fork-a"), _item("move")], updated.branches[0].items)
        self.assertEqual("move", self.canvas.current_entry().uuid)
        node = self.canvas._node_items["repeat"]
        row = node._parallels["fork"].lanes[0].rows[1]
        self._drag(self._repeat_point(row.center()), self._root_marker(0))
        self.assertEqual([_item("move"), _loop_with_fork()], self.canvas.get_entries())
        self.canvas.undo()
        self.canvas.undo()
        self.assertEqual([original], self.canvas.get_entries())

    def test_branch_loop_and_following_sibling_have_separate_click_targets(self) -> None:
        self.canvas.render_entries([_fork_with_loop()])
        QApplication.processEvents()
        node = self.canvas._node_items["fork"]
        loop = node._loops["inner"]
        lane = node._lanes[1]
        self.assertEqual("inner", node.item_uuid_at(loop.header.center()))
        self.assertEqual("inside", node.item_uuid_at(loop.child_rect(0).center()))
        self.assertEqual("after", node.item_uuid_at(lane.rows[1].center()))
        self.assertLess(loop.footer.bottom(), lane.rows[1].top())
        self.assertIsNone(node.context_item_uuid_at(loop.footer.center()))
        self.assertIn("inside", node.tooltip_at(loop.child_rect(0).center()))
        requests = []
        self.canvas.insert_loop_action_requested.connect(
            lambda uid, index: requests.append((uid, index))
        )
        self.canvas.insert_parallel_action_requested.connect(
            lambda uid, branch, index: requests.append((uid, branch, index))
        )
        for y in (lane.marker_y(0), loop.marker_y(0), loop.marker_y(1), lane.marker_y(1), lane.marker_y(2)):
            point = self._fork_point(QPointF(loop.center_x, y))
            QTest.mouseClick(self.viewport, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual([
            ("fork", "fork-right", 0), ("inner", 0), ("inner", 1),
            ("fork", "fork-right", 1), ("fork", "fork-right", 2),
        ], requests)
        edited = []
        self.canvas.edit_requested.connect(lambda: edited.append(self.canvas.current_entry().uuid))
        QTest.mouseDClick(
            self.viewport, Qt.MouseButton.LeftButton,
            pos=self._fork_point(loop.child_rect(0).center()),
        )
        self.assertEqual(["inside"], edited)
        self.assertTrue(self.canvas.insert_after_selection(_item("added")))
        self.assertEqual("added", self.canvas.current_entry().uuid)
        inner, after = self.canvas.get_entries()[0].branches[1].items
        self.assertEqual([_item("inside"), _item("added")], inner.items)
        self.assertEqual(_item("after"), after)

    def test_redo_and_clicking_the_loop_footer_cannot_target_hidden_nodes_or_the_fork(self) -> None:
        fork = _fork_with_loop()
        self.canvas.render_entries([fork])
        self.canvas.insert_at(_item("added"), InsertionTarget(1, "inner"))
        self.canvas.undo()
        self.canvas.toggle_container("inner")
        self.canvas.redo()
        self.assertIsNone(self.canvas.current_entry())
        self.assertFalse(self.canvas.delete_selected())
        self.canvas.toggle_container("inner")
        self.canvas.set_current_entry_row(0)
        layout = self.canvas._node_items["fork"]._loops["inner"]
        QTest.mouseClick(
            self.viewport, Qt.MouseButton.LeftButton, pos=self._fork_point(layout.footer.center()),
        )
        self.assertIsNone(self.canvas.current_entry())
        self.assertFalse(self.canvas.delete_selected())
        self.assertEqual([_item("inside"), _item("added")], layout.loop.items)

    def test_drag_between_inline_loop_and_branch_preserves_order_and_undo(self) -> None:
        original = _fork_with_loop()
        self.canvas.render_entries([original])
        QApplication.processEvents()
        node = self.canvas._node_items["fork"]
        loop = node._loops["inner"]
        self._drag(
            self._fork_point(node._lanes[1].rows[1].center()),
            self._fork_point(QPointF(loop.center_x, loop.marker_y(0))),
        )
        (inner,) = self.canvas.get_entries()[0].branches[1].items
        self.assertEqual([_item("after"), _item("inside")], inner.items)
        self.assertEqual("after", self.canvas.current_entry().uuid)
        node = self.canvas._node_items["fork"]
        lane = node._lanes[1]
        self._drag(
            self._fork_point(node._loops["inner"].child_rect(0).center()),
            self._fork_point(QPointF(lane.center_x, lane.marker_y(1))),
        )
        self.assertEqual([original], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([inner], self.canvas.get_entries()[0].branches[1].items)
        self.canvas.undo()
        self.assertEqual([original], self.canvas.get_entries())

    def test_loop_drop_accepts_external_task_but_rejects_its_own_ancestors(self) -> None:
        fork = _fork_with_loop()
        fork.branches[1].items[0].items.clear()
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        node = self.canvas._node_items["fork"]
        loop = node._loops["inner"]
        marker = QPointF(loop.center_x, loop.marker_y(0))
        for header in (node._header_rect(), loop.header):
            self._drag(self._fork_point(header.center()), self._fork_point(marker))
            self.assertEqual([fork], self.canvas.get_entries())
        target = InsertionTarget(0, "inner")
        self.assertFalse(self.canvas._move_entry("fork", target))
        self.assertFalse(self.canvas._move_entry("inner", target))
        self.assertFalse(self.canvas._undo_stack.canUndo())
        point = node.mapToScene(marker)
        self.canvas._on_external_action_drag_moved(point.x(), point.y())
        self.assertEqual(target, self.canvas._drop_target)
        self.assertTrue(node.is_loop_drop_pulsing)
        task = SubworkflowBlock("saved", "子任务", [_item("step")])
        self.canvas.insert_subworkflow_in_loop_requested.connect(
            lambda name, uid, index: self.canvas.insert_subworkflow_into_loop(uid, index, task)
        )
        self.canvas._on_task_dropped(task.name, point.x(), point.y())
        inner, after = self.canvas.get_entries()[0].branches[1].items
        self.assertEqual([task], inner.items)
        self.assertEqual(_item("after"), after)
        self.assertEqual("saved", self.canvas.current_entry().uuid)
        self.assertIsNone(self.canvas._drop_target)
        self.canvas.undo()
        self.assertEqual([fork], self.canvas.get_entries())

    def test_undo_commands_do_not_keep_a_closed_canvas_alive(self) -> None:
        canvas = WorkflowCanvasWidget()
        canvas.insert_entry(_parallel())
        canvas.insert_action_into_parallel("fork", "fork-left", 1, _item("extra").definition)
        canvas.undo()
        canvas.redo()
        canvas.close()
        closed = ref(canvas)
        del canvas
        self.assertIsNone(closed())

    def test_drag_subworkflow_into_branch_then_out_preserves_identity_and_undo(self) -> None:
        task = SubworkflowBlock("task", "回位", [_item("nested")], "saved-id", 4)
        self.canvas.render_entries([task, _parallel()])
        QApplication.processEvents()
        published = []
        self.canvas.sequence_changed.connect(lambda: published.append(True))
        source = self.canvas._node_items["task"]
        self._drag(
            self.view.mapFromScene(source.sceneBoundingRect().center()),
            self._branch_point(1, 1, marker=True),
        )
        (block,) = self.canvas.get_entries()
        self.assertEqual([_item("fork-b"), task], block.branches[1].items)
        self._drag(self._branch_point(1, 1), self._root_marker(-1))
        self.assertEqual([_parallel(), task], self.canvas.get_entries())
        self.assertEqual(2, len(published))
        self.canvas.undo()
        self.assertEqual([block], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([task, _parallel()], self.canvas.get_entries())
        self.canvas.redo()
        self.canvas.redo()
        self.assertEqual([_parallel(), task], self.canvas.get_entries())

    def test_only_child_moves_to_root_and_can_refill_empty_branch(self) -> None:
        self.canvas.render_entries([_parallel()])
        QApplication.processEvents()
        self._drag(self._branch_point(0, 0), self._root_marker(0))
        first, block = self.canvas.get_entries()
        self.assertEqual("fork-a", first.uuid)
        self.assertEqual([], block.branches[0].items)
        source = self.canvas._node_items[first.uuid]
        self._drag(
            self.view.mapFromScene(source.sceneBoundingRect().center()),
            self._branch_point(0, 0, marker=True),
        )
        self.assertEqual([_parallel()], self.canvas.get_entries())

    def test_branch_nodes_move_between_loop_and_parallel(self) -> None:
        loop = LoopBlock("loop", [_item("loop-child")], 2)
        self.canvas.render_entries([loop, _parallel()])
        QApplication.processEvents()
        node = self.canvas._node_items["loop"]
        top = LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP
        position = node.mapToScene(QPointF(node.node_width / 2, top + 10))
        self._drag(self._branch_point(0, 0), self.view.mapFromScene(position))
        updated, block = self.canvas.get_entries()
        self.assertEqual(["fork-a", "loop-child"], [item.uuid for item in updated.items])
        self.assertEqual([], block.branches[0].items)
        node = self.canvas._node_items["loop"]
        self._drag(
            self.view.mapFromScene(node.mapToScene(QPointF(node.node_width / 2, top + 10))),
            self._branch_point(0, 0, marker=True),
        )
        self.assertEqual([loop, _parallel()], self.canvas.get_entries())

    def test_nested_empty_loop_can_be_opened_and_populated(self) -> None:
        inner = LoopBlock("inner", [], 3)
        outer = LoopBlock("outer", [inner], 2)
        self.canvas.render_entries([outer])
        QApplication.processEvents()
        node = self.canvas._node_items["outer"]
        point = node.mapToScene(QPointF(node.node_width / 2, LOOP_HEADER_HEIGHT + LOOP_SECTION_GAP + 20))
        QTest.mouseDClick(self.viewport, Qt.MouseButton.LeftButton, pos=self.view.mapFromScene(point))
        self.assertEqual([inner], self.canvas.current_scope_entries())
        self.assertEqual("主流程", self.canvas.root_scope_button.text())
        self.assertEqual("循环体 × 2", self.canvas.breadcrumb.current.text())
        self.canvas.insert_action_into_loop("inner", 0, _item("added").definition)
        self.canvas.leave_scope()
        self.assertEqual("added", self.canvas.get_entries()[0].items[0].items[0].definition.id)

    def test_deeper_card_opens_its_containing_loop_inside_the_correct_branch(self) -> None:
        fork = _fork_with_loop()
        nested = _parallel("nested")
        fork.branches[1].items[0].items.append(nested)
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        layout = self.canvas._node_items["fork"]._parallels["nested"]
        self.assertEqual(2, len(layout.lanes))
        self.assertLess(layout.header.bottom(), layout.lanes[0].rows[0].top())
        QTest.mouseDClick(
            self.viewport, Qt.MouseButton.LeftButton, pos=self._fork_point(layout.header.center()),
        )
        self.assertEqual([_item("inside"), nested], self.canvas.current_scope_entries())
        self.canvas.leave_scope()
        self.assertEqual(fork.branches[1].items, self.canvas.current_scope_entries())
        self.canvas.leave_scope()
        self.assertEqual([fork], self.canvas.current_scope_entries())

    def test_horizontal_drag_between_branches_and_reorder_within_one_branch(self) -> None:
        fork = _parallel()
        fork.branches[0].items.append(_item("extra"))
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        self._drag(self._branch_point(0, 0), self._branch_point(1, 0))
        left, right = self.canvas.get_entries()[0].branches
        self.assertEqual(["extra"], [item.uuid for item in left.items])
        self.assertEqual(["fork-b", "fork-a"], [item.uuid for item in right.items])
        self._drag(self._branch_point(1, 0), self._branch_point(1, 2, marker=True))
        right = self.canvas.get_entries()[0].branches[1]
        self.assertEqual(["fork-a", "fork-b"], [item.uuid for item in right.items])

    def test_move_between_two_parallel_blocks_is_atomic(self) -> None:
        self.canvas.render_entries([_parallel(), _parallel("other")])
        self.canvas.fit_workflow()
        QApplication.processEvents()
        self._drag(self._branch_point(1, 0), self._branch_point(0, 0, marker=True, uid="other"))
        source, destination = self.canvas.get_entries()
        self.assertEqual([], source.branches[1].items)
        self.assertEqual(["fork-b", "other-a"], [item.uuid for item in destination.branches[0].items])
        self.canvas.undo()
        self.assertEqual([_parallel(), _parallel("other")], self.canvas.get_entries())

    def test_drag_from_long_branch_scrolls_to_reach_outer_marker(self) -> None:
        fork = _parallel()
        fork.branches[0].items.extend(_item(str(i)) for i in range(5))
        self.canvas.resize(650, 385)
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        scroll = self.view.verticalScrollBar()
        scroll.setValue(scroll.minimum() + 100)
        start = self._branch_point(0, 0)
        self.assertTrue(self.viewport.rect().contains(start))
        self.assertFalse(self.viewport.rect().contains(self._root_marker(-1)))
        edge = QPoint(start.x(), self.viewport.height() - 3)
        QTest.mousePress(self.viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.viewport, edge, delay=15)
        self.assertTrue(self.view._drag_scroll.isActive())
        target = self.canvas._drop_target
        preview = self.canvas._node_items["fork"].drag_preview
        anchor = self.view.mapFromScene(preview.scenePos())
        # Advance the timer directly, without depending on CI frame timing.
        for _ in range(10):
            self.view._scroll_during_drag()
        self.assertNotEqual(target, self.canvas._drop_target)
        self.assertEqual(anchor, self.view.mapFromScene(preview.scenePos()))
        for _ in range(60):
            if not self.view._drag_scroll.isActive():
                break
            self.view._scroll_during_drag()
        end = self._root_marker(-1)
        self.assertTrue(self.viewport.rect().contains(end))
        QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=end)
        self.assertFalse(self.view._drag_scroll.isActive())
        self.assertEqual("fork-a", self.canvas.get_entries()[-1].uuid)
        self.canvas.undo()
        self.assertEqual([fork], self.canvas.get_entries())

    def test_release_beyond_viewport_cannot_drop_on_hidden_branch_nodes(self) -> None:
        fork = _parallel()
        fork.branches[0].items.extend(_item(str(i)) for i in range(5))
        self.canvas.resize(650, 385)
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        self.view.verticalScrollBar().setValue(100)
        start = self._branch_point(0, 0)
        hidden = self._branch_point(0, 4, marker=True)
        self.assertFalse(self.viewport.rect().contains(hidden))
        QTest.mousePress(self.viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.viewport, QPoint(start.x(), self.viewport.height() - 2), delay=15)
        self.assertTrue(self.view._drag_scroll.isActive())
        QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=hidden)
        self.assertFalse(self.view._drag_scroll.isActive())
        self.assertEqual([fork], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_escape_stops_sideways_scroll_without_moving_the_node(self) -> None:
        fork = _parallel()
        fork.branches.extend(ParallelBranch(str(i), []) for i in range(3))
        self.canvas.resize(600, 650)
        self.canvas.render_entries([fork])
        QApplication.processEvents()
        scroll = self.view.horizontalScrollBar()
        scroll.setValue(scroll.minimum())
        start = self._branch_point(0, 0)
        edge = QPoint(self.viewport.width() - 3, start.y())
        QTest.mousePress(self.viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.viewport, edge, delay=15)
        self.assertTrue(self.view._drag_scroll.isActive())
        self.view._scroll_during_drag()
        self.assertGreater(scroll.value(), scroll.minimum())
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        self.assertFalse(self.view._drag_scroll.isActive())
        QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=edge)
        self.assertEqual([fork], self.canvas.get_entries())

    def test_an_emptied_branch_can_be_removed_without_deleting_its_neighbors(self) -> None:
        fork = _parallel()
        fork.branches.insert(1, ParallelBranch("middle", [], "待补充"))
        self.canvas.render_entries([fork])
        self.canvas.set_current_entry_row(0)
        menu = self.canvas._create_context_menu()
        self.assertFalse(any(action.text().startswith("删除空分支") for action in menu.actions()))
        delete = next(action for action in menu.actions() if action.text() == "删除分支")
        choices = delete.menu().actions()
        self.assertEqual(3, len(choices))
        self.assertEqual("分支 2「待补充」 · 空", choices[1].text())
        choices[1].trigger()
        self.assertEqual([_parallel()], self.canvas.get_entries())
        self.canvas.undo()
        self.assertEqual([fork], self.canvas.get_entries())
        self.canvas.render_entries([ParallelBlock("two", fork.branches[:2])])
        self.canvas.set_current_entry_row(0)
        menu = self.canvas._create_context_menu()
        self.assertFalse(any(action.text().startswith("删除空分支") for action in menu.actions()))

    def test_header_has_one_branch_list_including_initial_and_later_branches(self) -> None:
        initial = ParallelBlock("fork", [ParallelBranch(str(i), []) for i in range(3)])
        self.canvas.render_entries([initial])
        self.canvas.add_parallel_branch_requested.connect(
            lambda uid: self.canvas.add_parallel_branch(uid, _item("wait").definition)
        )
        expected = [f"分支 {i} · 空" for i in range(1, 4)]
        for count in range(3, DEFAULT_MAX_PARALLEL_BRANCHES + 1):
            QApplication.processEvents()
            header = self.canvas._node_items["fork"]._header_rect().center()
            menu = self.canvas._context_menu_at(self._fork_point(header))
            self.assertIsNotNone(menu)
            branch_actions = [a for a in menu.actions() if "分支" in a.text()]
            self.assertEqual(["新增并行分支", "删除分支"], [a.text() for a in branch_actions])
            add, delete = branch_actions
            self.assertEqual(expected, [a.text() for a in delete.menu().actions()])
            self.assertEqual(count < DEFAULT_MAX_PARALLEL_BRANCHES, add.isEnabled())
            if add.isEnabled():
                add.trigger()
                expected.append(f"分支 {count + 1} · 1 个节点")

        full = self.canvas.get_entries()
        with patch("src.gui.views.workflow_canvas.widget.ask_confirmation", return_value=True):
            delete.menu().actions()[-1].trigger()
        self.assertEqual(full[0].branches[:-1], self.canvas.get_entries()[0].branches)
        menu = self.canvas._create_context_menu()
        actions = {a.text(): a for a in menu.actions()}
        self.assertTrue(actions["新增并行分支"].isEnabled())
        self.assertEqual(expected[:-1], [a.text() for a in actions["删除分支"].menu().actions()])
        self.canvas.undo()
        self.assertEqual(full, self.canvas.get_entries())

    def test_cancel_drag_clears_marker_and_never_commits_on_release(self) -> None:
        self.canvas.render_entries([_parallel()])
        QApplication.processEvents()
        node = self.canvas._node_items["fork"]
        start = self._branch_point(0, 0)
        end = self._branch_point(1, 0, marker=True)
        QTest.mousePress(self.viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(self.viewport, end, delay=15)
        self.assertEqual("fork-a", node.drag_preview.node_id)
        self.assertEqual(InsertionTarget(0, "fork", "fork-right"), node._drop_target)
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        self.assertIsNone(node.drag_preview)
        self.assertIsNone(node._drop_target)
        QTest.mouseRelease(self.viewport, Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual([_parallel()], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_drop_onto_self_or_outside_lanes_does_not_move_the_block(self) -> None:
        self.canvas.render_entries([_parallel()])
        QApplication.processEvents()
        node = self.canvas._node_items["fork"]
        header = self.view.mapFromScene(node.mapToScene(QPointF(node.node_width / 2, 24)))
        self._drag(header, self._branch_point(1, 0, marker=True))
        self.assertFalse(self.canvas._move_entry("fork", InsertionTarget(0, "fork", "fork-left")))
        self._drag(self._branch_point(0, 0), QPoint(4, 4))
        self.assertEqual([_parallel()], self.canvas.get_entries())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_curves_and_last_insert_marker_do_not_overlap(self) -> None:
        self.canvas.render_entries([_parallel()])
        node = self.canvas._node_items["fork"]
        x = PARALLEL_BRANCH_PADDING + PARALLEL_BRANCH_WIDTH / 2
        marker = QPointF(x, node._parallel_marker_y(1))
        bottom = node.node_height - PARALLEL_FOOTER_HEIGHT - PARALLEL_SECTION_GAP
        self.assertLessEqual(marker.y() + PARALLEL_CHILD_GAP / 2, bottom)
        self.assertEqual(("fork-left", 1), node._parallel_insertion_at(marker))
        self.assertIsNone(node.parallel_drop_target(QPointF(x, bottom + 5)))
        start = QPointF(x, bottom)
        end = QPointF(node.node_width / 2, bottom + PARALLEL_SECTION_GAP)
        for a, b in ((start, end), (QPointF(end.x(), 0), QPointF(x, PARALLEL_SECTION_GAP))):
            path = _parallel_connector(a, b)
            self.assertEqual(a, path.pointAtPercent(0))
            self.assertEqual(b, path.pointAtPercent(1))
            self.assertEqual(QPainterPath.ElementType.CurveToElement, path.elementAt(1).type)
            self.assertEqual(a.x(), path.elementAt(1).x)
            self.assertEqual(b.x(), path.elementAt(path.elementCount() - 2).x)
