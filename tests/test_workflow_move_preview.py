"""Mouse-driven checks for temporary layouts and their lifetime."""

from __future__ import annotations

import unittest
from typing import ClassVar

from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceItem,
    SubworkflowBlock,
)
from src.gui.views.workflow_canvas import InsertionTarget, WorkflowCanvasWidget
from src.gui.views.workflow_canvas.tokens import MOVE_REFLOW_MS, canvas_colors

_LEFT = Qt.MouseButton.LeftButton


def _wait(uid: str) -> SequenceItem:
    return SequenceItem(uid, ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 1}))


def _left_arm(uid: str) -> SequenceItem:
    params = {"目标": "机械臂", "臂": "左", "模式": "move_l", "点位": [0.0] * 6}
    return SequenceItem(uid, ActionDefinition(uid, uid, ActionType.MOVE, params))


def _fork() -> ParallelBlock:
    loop = LoopBlock("loop", [_wait("a"), _wait("b"), _wait("c")], 2)
    task = SubworkflowBlock("task", "子流程", [_wait("child")])
    return ParallelBlock(
        "fork", [ParallelBranch("left", [loop]), ParallelBranch("right", [task, _wait("d")])]
    )


class MovePreviewTests(unittest.TestCase):
    app: ClassVar[QApplication]

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.canvas = WorkflowCanvasWidget()
        self.canvas.resize(380, 390)
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.view = self.canvas.view
        self.viewport = self.view.viewport()
        self.preview = self.view.move_preview
        self.canvas.render_entries([_fork()])
        self.app.processEvents()
        self.canvas.fit_workflow()
        self.changes = QSignalSpy(self.canvas.sequence_changed)

    def _position(self, uid: str) -> QPoint:
        for node in self.canvas._node_items.values():
            if card := node.card_layouts.get(uid):
                return self.view.mapFromScene(node.mapToScene(card.header.center()))
        self.fail(f"Missing visible card {uid}")

    def _drag(self, uid: str, target: InsertionTarget) -> QPoint:
        point = self.view.mapFromScene(self.canvas._insertion_center(target))
        QTest.mousePress(self.viewport, _LEFT, pos=self._position(uid))
        QTest.mouseMove(self.viewport, point)
        return point

    def _dwell(self) -> None:
        # Advance only the clock under test, without depending on CI frame rates.
        self.assertTrue(self.preview.delay.isActive())
        self.preview.delay.stop()
        self.preview.delay.timeout.emit()

    def _foreground(self, *, logical_viewport: bool = True) -> QImage:
        # A 200% QWidget reports logical viewport dimensions. A pixmap tile
        # reports physical pixels, even for the exact same scene transform.
        image = QImage(self.viewport.size() * 2, QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(2)
        image.fill(Qt.GlobalColor.transparent)
        area = self.viewport.rect()
        with QPainter(image) as painter:
            if logical_viewport:
                painter.setWindow(area)
                painter.setViewport(area)
            painter.setWorldTransform(self.view.viewportTransform())
            self.view.drawForeground(painter, self.view.mapToScene(area).boundingRect())
        return image

    def test_high_dpi_preview_keeps_other_lanes_and_bottom_rows_visible(self) -> None:
        self._drag("a", InsertionTarget(1, "fork", "right"))
        self._dwell()
        for time in (MOVE_REFLOW_MS // 3, self.preview.duration()):
            self.preview.setCurrentTime(time)
            self.assertEqual(self._foreground(), self._foreground(logical_viewport=False))

    def test_thumbnail_follows_pointer_and_pluses_match_the_committed_slots(self) -> None:
        point = self._drag("a", InsertionTarget(1, "fork", "right"))
        owner = self.canvas._node_items["fork"]
        thumb = owner.drag_preview
        assert thumb is not None
        initial = thumb.sceneBoundingRect()
        self.assertFalse(initial.contains(self.view.mapToScene(point)))
        self._dwell()
        self.preview.setCurrentTime(self.preview.duration())
        self.assertEqual(thumb.sceneBoundingRect(), initial)
        self.assertIs(owner.drag_preview, thumb)
        moved = point + QPoint(3, 2)
        QTest.mouseMove(self.viewport, moved)
        delta = self.view.mapToScene(moved) - self.view.mapToScene(point)
        expected = initial.center() + delta
        self.assertLess((thumb.sceneBoundingRect().center() - expected).manhattanLength(), 0.01)
        self.assertTrue(self.viewport.rect().contains(self.view.mapFromScene(expected)))

        image = self._foreground()
        thumb.setOpacity(0)
        self.assertNotEqual(image, self._foreground())
        QTest.mouseRelease(self.viewport, _LEFT, pos=moved)
        self.assertFalse(self.preview.has_layout)
        for slot in (
            InsertionTarget(0),
            InsertionTarget(1, "loop"),
            InsertionTarget(0, "fork", "right"),
            InsertionTarget(2, "fork", "right"),
            InsertionTarget(3, "fork", "right"),
        ):
            center = self.view.mapFromScene(self.canvas._insertion_center(slot)) * 2
            # A solid accent disk, not just the vertical connector or a dash.
            accent = canvas_colors().accent.rgb()
            colored = sum(
                image.pixelColor(center.x() + x, center.y() + y).rgb() == accent
                for x in range(-10, 11)
                for y in range(-10, 11)
            )
            self.assertGreater(colored, 100, slot)

    def test_interrupted_branch_animation_continues_from_its_current_frame(self) -> None:
        self._drag("a", InsertionTarget(0, "fork", "right"))
        self._dwell()
        self.preview.setCurrentTime(MOVE_REFLOW_MS // 3)
        before = self._foreground()
        point = self.view.mapFromScene(
            self.canvas._insertion_center(InsertionTarget(2, "fork", "right"))
        )
        QTest.mouseMove(self.viewport, point)
        self.assertTrue(self.preview.has_layout)
        self.assertFalse(self.preview.destinations)
        self._dwell()
        self.preview.setCurrentTime(0)
        # The left loop is still closing the gap. Its position must not
        # jump back to the original document while the right lane changes.
        left = before.rect()
        left.setWidth(left.width() // 2)
        self.assertEqual(before.copy(left), self._foreground().copy(left))
        self.preview.setCurrentTime(self.preview.duration())
        self.assertNotEqual(before.copy(left), self._foreground().copy(left))
        QTest.mouseRelease(self.viewport, _LEFT, pos=point)
        self.assertEqual(self.changes.count(), 1)

    def test_gutter_keeps_geometry_but_cannot_commit_the_previous_target(self) -> None:
        point = self._drag("a", InsertionTarget(1, "fork", "right"))
        self._dwell()
        self.preview.setCurrentTime(self.preview.duration())
        node = self.canvas._node_items["fork"]
        left, right = node._lanes
        gutter_x = (left.left + left.width + right.left) / 2
        x = self.view.mapFromScene(node.mapToScene(gutter_x, 0)).x()
        gutter = QPoint(x, point.y())
        QTest.mouseMove(self.viewport, gutter)
        self.assertTrue(self.preview.has_layout)
        self.assertFalse(self.preview.destinations)
        self.assertIsNone(self.canvas._drop_target)
        QTest.mouseRelease(self.viewport, _LEFT, pos=gutter)
        self.assertFalse(self.preview.has_layout)
        self.assertFalse(self.preview.delay.isActive())
        self.assertEqual(self.canvas.get_entries(), [_fork()])
        self.assertEqual(self.changes.count(), 0)

    def test_group_crosses_loop_and_branch_only_when_released(self) -> None:
        QTest.mouseClick(self.viewport, _LEFT, pos=self._position("b"))
        QTest.mouseClick(
            self.viewport, _LEFT, Qt.KeyboardModifier.ShiftModifier, self._position("a")
        )
        original = self.canvas._node_items["fork"]
        before = self._position("c")
        target = InsertionTarget(1, "fork", "right")
        point = self._drag("b", target)
        self.assertFalse(self.preview.destinations)
        self._dwell()
        self.assertEqual({"a", "b"}, set(self.preview.destinations))
        self.assertIs(self.canvas.scene.mouseGrabberItem(), original)
        self.assertFalse(original.is_loop_drop_pulsing)
        self.assertEqual(QAbstractAnimation.State.Running, self.preview.state())
        self.preview.setCurrentTime(MOVE_REFLOW_MS // 3)
        intermediate = self.viewport.grab().toImage()
        self.preview.setCurrentTime(self.preview.duration())
        self.assertNotEqual(intermediate, self.viewport.grab().toImage())
        self.assertEqual(self._position("c"), before)
        self.assertEqual(self.canvas.get_entries(), [_fork()])
        self.assertFalse(self.canvas._undo_stack.canUndo())
        self.assertEqual(self.changes.count(), 0)
        self.assertEqual(self.canvas._drop_target, target)
        proposed = {
            uid: self.view.mapFromScene(dest.header.center())
            for uid, dest in self.preview.destinations.items()
        }
        self.assertLess(proposed["a"].y(), proposed["b"].y())
        QTest.mouseRelease(self.viewport, _LEFT, pos=point)
        self.assertFalse(self.preview.destinations)
        self.assertEqual(self.changes.count(), 1)
        self.assertEqual(self.canvas._undo_stack.count(), 1)
        for uid, position in proposed.items():
            self.assertLessEqual((self._position(uid) - position).manhattanLength(), 2)
        self.assertEqual(("a", "b"), self.canvas.selected_entry_ids())
        self.canvas.undo()
        self.assertEqual(self.canvas.get_entries(), [_fork()])

    def test_retarget_during_animation_and_release_at_last_slot(self) -> None:
        self.canvas.render_entries([_wait(uid) for uid in "abcd"])
        self.canvas.fit_workflow()
        first = self._drag("a", InsertionTarget(2))
        self._dwell()
        self.preview.setCurrentTime(30)
        QTest.mouseMove(self.viewport, first + QPoint(1, 1))
        self.assertFalse(self.preview.delay.isActive())
        self.assertIn("a", self.preview.destinations)
        last = self.view.mapFromScene(self.canvas._insertion_center(InsertionTarget(4)))
        QTest.mouseMove(self.viewport, last)
        self.assertFalse(self.preview.destinations)
        self.assertEqual(QAbstractAnimation.State.Stopped, self.preview.state())
        self._dwell()
        self.assertEqual(InsertionTarget(4), self.canvas._drop_target)
        self.assertEqual(self.changes.count(), 0)
        # Don't wait for the animation, or for a last (possibly coalesced) move.
        QTest.mouseRelease(self.viewport, _LEFT, pos=first)
        self.assertEqual(["b", "a", "c", "d"], [e.uuid for e in self.canvas.get_entries()])
        self.assertFalse(self.preview.delay.isActive())
        self.assertFalse(self.preview.destinations)
        self.assertEqual(1, self.changes.count())

    def _unequal_branches(self) -> tuple[QPoint, QPoint]:
        fork = ParallelBlock(
            "fork",
            [
                ParallelBranch("left", [_wait(str(i)) for i in range(15)]),
                ParallelBranch("right", [_wait("other")]),
            ],
        )
        self.canvas.render_entries([fork])
        self.view.reset_zoom()
        self.app.processEvents()
        node = self.canvas._node_items["fork"]
        self.view.centerOn(node.mapToScene(node.card_layouts["11"].header.center()))
        bar = self.view.horizontalScrollBar()
        bar.setValue((bar.minimum() + bar.maximum()) // 2)
        start = self._position("11")
        slot = InsertionTarget(1, "fork", "right")
        marker = self.view.mapFromScene(node.insertion_center(slot))
        self.assertLess(marker.y(), 0)
        end = QPoint(marker.x(), start.y())
        self.assertTrue(self.viewport.rect().contains(end))
        return start, end

    def test_edge_scroll_defers_preview_even_when_insertion_index_stays_the_same(self) -> None:
        start, end = self._unequal_branches()
        QTest.mousePress(self.viewport, _LEFT, pos=start)
        QTest.mouseMove(self.viewport, end)
        self._dwell()
        target = self.canvas._drop_target
        self.assertIn("11", self.preview.destinations)
        edge = QPoint(end.x(), self.viewport.height() - 3)
        QTest.mouseMove(self.viewport, edge)
        previous = self.view.verticalScrollBar().value()
        self.view._scroll_during_drag()
        self.assertGreater(self.view.verticalScrollBar().value(), previous)
        self.assertEqual(target, self.canvas._drop_target)
        self.assertFalse(self.preview.destinations)
        QTest.mouseMove(self.viewport, end)
        self._dwell()
        self.assertIn("11", self.preview.destinations)
        QTest.mouseRelease(self.viewport, _LEFT, pos=end)
        self.assertEqual(self.changes.count(), 1)

    def test_short_branch_revealed_in_preview_without_scrolling_until_commit(self) -> None:
        start, end = self._unequal_branches()
        original = self.view.verticalScrollBar().value()
        for cancel in (True, False):
            QTest.mousePress(self.viewport, _LEFT, pos=start)
            QTest.mouseMove(self.viewport, end)
            self._dwell()
            self.preview.setCurrentTime(self.preview.duration())
            proposed = self.view.mapFromScene(self.preview.destinations["11"].header.center())
            self.assertTrue(self.viewport.rect().contains(proposed))
            self.assertEqual(self.view.verticalScrollBar().value(), original)
            if cancel:
                QTest.keyClick(self.viewport, Qt.Key.Key_Escape)
            QTest.mouseRelease(self.viewport, _LEFT, pos=end)
            if cancel:
                self.assertEqual(self.view.verticalScrollBar().value(), original)
                self.assertEqual(self._position("11"), start)
            else:
                self.assertLessEqual((self._position("11") - proposed).manhattanLength(), 2)
        self.assertEqual(self.changes.count(), 1)

    def test_unchanged_and_recursive_moves_never_show_a_projection(self) -> None:
        same = self._drag("b", InsertionTarget(2, "loop"))
        self.assertFalse(self.preview.delay.isActive())
        self.assertIsNone(self.canvas._drop_target)
        self.assertFalse(self.preview.destinations)
        QTest.mouseRelease(self.viewport, _LEFT, pos=same)
        recursive = self._drag("loop", InsertionTarget(1, "loop"))
        self.assertIsNone(self.canvas._drop_target)
        self.assertFalse(self.preview.delay.isActive())
        QTest.mouseRelease(self.viewport, _LEFT, pos=recursive)
        self.assertEqual(self.canvas.get_entries(), [_fork()])
        self.assertEqual(0, self.changes.count())
        self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_esc_while_waiting_or_animated_cannot_leak_a_late_preview(self) -> None:
        for dwell in (False, True):
            with self.subTest(dwell=dwell):
                point = self._drag("a", InsertionTarget(1, "fork", "right"))
                self.assertTrue(self.preview.delay.isActive())
                if dwell:
                    self._dwell()
                    self.assertTrue(self.preview.destinations)
                QTest.keyClick(self.viewport, Qt.Key.Key_Escape)
                QTest.mouseRelease(self.viewport, _LEFT, pos=point)
                self.assertFalse(self.preview.delay.isActive())
                self.assertFalse(self.preview.destinations)
                self.assertEqual(QAbstractAnimation.State.Stopped, self.preview.state())
                self.assertEqual(self.canvas.get_entries(), [_fork()])
                self.assertFalse(self.canvas._undo_stack.canUndo())

    def test_leaving_target_and_losing_window_focus_restore_real_scene(self) -> None:
        point = self._drag("task", InsertionTarget(1, "loop"))
        self._dwell()
        self.assertIn("task", self.preview.destinations)
        QTest.mouseMove(self.viewport, QPoint(3, 3))
        self.assertFalse(self.preview.destinations)
        self.assertIsNone(self.canvas._drop_target)
        QTest.mouseMove(self.viewport, point)
        self._dwell()
        QApplication.sendEvent(self.view, QEvent(QEvent.Type.WindowDeactivate))
        self.assertFalse(self.preview.destinations)
        self.assertIsNone(self.canvas._drag_source)
        self.assertFalse(self.canvas._node_items["fork"].is_dragging)
        self.assertEqual(self.changes.count(), 0)

    def test_conflict_follows_the_preview_but_does_not_leak_into_the_real_scene(self) -> None:
        fork = ParallelBlock(
            "fork",
            [
                ParallelBranch("left", [_left_arm("fixed")]),
                ParallelBranch("right", [_wait("idle")]),
            ],
        )
        self.canvas.render_entries([SubworkflowBlock("sub", "子流程", [_left_arm("moving"), fork])])
        self.assertTrue(self.canvas.enter_subworkflow("sub"))
        self.canvas.fit_workflow()
        target = InsertionTarget(1, "fork", "right")
        point = self._drag("moving", target)
        self._dwell()
        self.assertTrue(self.preview.destinations["moving"].conflict)
        self.assertFalse(self.canvas._node_items["fork"].has_conflict("moving"))
        QTest.mouseRelease(self.viewport, _LEFT, pos=point)
        self.assertTrue(self.canvas._node_items["fork"].has_conflict("moving"))

        for cancel in (True, False):
            point = self._drag("moving", InsertionTarget(0))
            self._dwell()
            self.assertFalse(self.preview.destinations["moving"].conflict)
            self.assertTrue(self.canvas._node_items["fork"].has_conflict("moving"))
            if cancel:
                QTest.keyClick(self.viewport, Qt.Key.Key_Escape)
            QTest.mouseRelease(self.viewport, _LEFT, pos=point)
            self.assertEqual(self.canvas._node_items["fork"].has_conflict("fixed"), cancel)
        self.assertEqual(self.changes.count(), 2)

    def test_folded_loop_stays_folded_when_dragged_out_of_its_branch(self) -> None:
        self.assertTrue(self.canvas.toggle_container("loop"))
        self.canvas.fit_workflow()
        point = self._drag("loop", InsertionTarget(1))
        self._dwell()
        self.preview.setCurrentTime(MOVE_REFLOW_MS // 2)
        self.assertIsNone(self.preview.destinations["loop"].footer)
        self.assertFalse(self.viewport.grab().isNull())
        QTest.mouseRelease(self.viewport, _LEFT, pos=point)
        self.assertEqual(["fork", "loop"], [entry.uuid for entry in self.canvas.get_entries()])
        self.assertNotIn("a", self.canvas._node_items["loop"].card_layouts)
        self.assertEqual(1, self.changes.count())

    def test_rebuild_during_preview_discards_all_old_graphics(self) -> None:
        self._drag("loop", InsertionTarget(1, "fork", "right"))
        self._dwell()
        self.assertIsNotNone(self.preview.destinations["loop"].footer)
        self.canvas.render_entries([_wait("replacement")])
        self.app.processEvents()
        self.assertFalse(self.preview.destinations)
        self.assertFalse(self.preview.delay.isActive())
        self.assertEqual(QAbstractAnimation.State.Stopped, self.preview.state())
        self.assertEqual([_wait("replacement")], self.canvas.get_entries())
