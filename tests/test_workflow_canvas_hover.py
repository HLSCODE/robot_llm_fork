"""Exercise the actual painted regions in a single nested canvas item."""

from __future__ import annotations

import unittest
from itertools import product
from typing import ClassVar
from unittest.mock import patch

from PySide6.QtCore import QAbstractAnimation, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyleOptionGraphicsItem
from shiboken6 import isValid

from src.domain.models import (
    ActionDefinition,
    ActionType,
    LoopBlock,
    ParallelBlock,
    ParallelBranch,
    SequenceItem,
    SequenceItemStatus,
    SubworkflowBlock,
)
from src.gui.theme import DARK_COLORS, LIGHT_COLORS, build_palette
from src.gui.views.workflow_canvas import InsertionTarget, WorkflowCanvasWidget
from src.gui.views.workflow_canvas.items import WorkflowNodeItem
from src.gui.views.workflow_canvas.tokens import STATUS_COLORS, canvas_colors, subworkflow_colors


def _item(uid: str) -> SequenceItem:
    return SequenceItem(uid, ActionDefinition("wait", "等待", ActionType.WAIT, {"wait_seconds": 1}))


def _fork() -> ParallelBlock:
    loop = LoopBlock("loop", [_item("a"), _item("b")], 2)
    task = SubworkflowBlock("task", "子流程", [_item("child")])
    return ParallelBlock("fork", [ParallelBranch("left", [loop]), ParallelBranch("right", [task])])


def _render(node: WorkflowNodeItem) -> QImage:
    image = QImage(
        node.boundingRect().toAlignedRect().size(), QImage.Format.Format_ARGB32_Premultiplied
    )
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        node.paint(painter, QStyleOptionGraphicsItem())
    return image


class CanvasHoverTests(unittest.TestCase):
    app: ClassVar[QApplication]

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.canvas = WorkflowCanvasWidget()
        # Keep every mouse target on Qt's 800px offscreen desktop even at 2x.
        self.canvas.resize(380, 390)
        self.canvas.render_entries([_fork()])
        self.canvas.show()
        self.addCleanup(self.canvas.close)
        self.app.processEvents()
        self.canvas.fit_workflow()
        self.app.processEvents()
        self.node = self.canvas._node_items["fork"]
        self.hover = self.node._hover
        self.cards = self.node._layout.cards
        self.view = self.canvas.view
        QTest.mouseMove(self.view.viewport(), QPoint(3, 3))
        self.hover.setCurrentTime(self.hover.duration())

    def _move(self, pos: QPointF) -> None:
        point = self.view.mapFromScene(self.node.mapToScene(pos))
        QTest.mouseMove(self.view.viewport(), point)

    def _highlight(self, rect: QRectF) -> QImage:
        self._move(rect.center())
        self.hover.setCurrentTime(self.hover.duration())
        return _render(self.node)

    def test_cursor_tracks_actions_not_the_bounds_of_the_enclosing_item(self) -> None:
        fork = self.node._parallels["fork"]
        loop = self.node._loops["loop"]
        label, _, _ = self.node._parallel_branch_label(1, fork.entry.branches[1])
        lane = fork.lanes[1]
        loop_gap = QPointF(loop.header.left() - 15, loop.rows[0].center().y())
        branch_gap = QPointF(lane.center_x - 45, fork.lane_bottom - 40)
        arrow = Qt.CursorShape.ArrowCursor
        grab = Qt.CursorShape.OpenHandCursor
        link = Qt.CursorShape.PointingHandCursor
        for name, point, expected in (
            ("loop gap", loop_gap, arrow),
            ("action", loop.rows[0].center(), grab),
            ("loop plus", QPointF(loop.center_x, loop.marker_y(1)), link),
            ("loop header", loop.header.center(), grab),
            ("fold toggle", self.node.fold_toggle_rect("loop").center(), link),
            ("loop exit", loop.footer.center(), arrow),
            ("fork header", fork.header.center(), grab),
            ("branch", label.center(), link),
            ("branch plus", QPointF(lane.center_x, lane.marker_y(0)), link),
            ("subworkflow", lane.rows[0].center(), grab),
            ("branch gap", branch_gap, arrow),
            ("connector", QPointF(lane.center_x, fork.lane_bottom - 8), arrow),
            ("join", fork.footer.center(), arrow),
        ):
            with self.subTest(region=name):
                self._move(point)
                self.assertEqual(expected, self.view.viewport().cursor().shape())
        self.assertEqual("fork", self.hover.target)

    def test_drag_release_rechecks_the_card_under_the_pointer_after_relayout(self) -> None:
        lane = self.node._parallels["fork"].lanes[1]
        source = self.cards["a"].header.center()
        marker = QPointF(lane.center_x, lane.marker_y(1))
        start = self.view.mapFromScene(self.node.mapToScene(source))
        end = self.view.mapFromScene(self.node.mapToScene(marker))
        viewport = self.view.viewport()
        self._move(source)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, end)
        self.assertEqual(Qt.CursorShape.ClosedHandCursor, viewport.cursor().shape())
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
        # Removing one row from the taller lane recenters the scene. The
        # original + is now over the subworkflow, without a second mouse move.
        node = self.canvas._node_items["fork"]
        pos = node.mapFromScene(self.view.mapToScene(end))
        self.assertEqual("task", node.context_item_uuid_at(pos))
        self.assertEqual(Qt.CursorShape.OpenHandCursor, viewport.cursor().shape())
        self.assertEqual("task", node._hover.target)

    def test_pan_and_cancelled_drag_restore_the_cursor_at_release(self) -> None:
        viewport = self.view.viewport()
        card = self.cards["a"].header.center()
        start = self.view.mapFromScene(self.node.mapToScene(card))
        left = Qt.MouseButton.LeftButton
        ctrl = Qt.KeyboardModifier.ControlModifier
        self._move(card)
        QTest.mousePress(viewport, left, ctrl, start)
        self.assertEqual(Qt.CursorShape.ClosedHandCursor, viewport.cursor().shape())
        QTest.mouseRelease(viewport, left, ctrl, start)
        self.assertEqual(Qt.CursorShape.OpenHandCursor, viewport.cursor().shape())

        QTest.mousePress(viewport, left, pos=start)
        blank = QPoint(8, viewport.height() // 2)
        QTest.mouseMove(viewport, blank)
        self.assertEqual(Qt.CursorShape.ClosedHandCursor, viewport.cursor().shape())
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        QTest.mouseRelease(viewport, left, pos=blank)
        self.assertEqual(Qt.CursorShape.ArrowCursor, viewport.cursor().shape())

    def test_subworkflow_uses_the_same_visual_cues_at_root_in_loops_and_in_branches(self) -> None:
        self.addCleanup(self.app.setPalette, self.app.palette())
        task = SubworkflowBlock("sub", "试管架取放流程与检测" * 3, [_item("inside")])
        root = WorkflowNodeItem("sub", task)
        loop = WorkflowNodeItem("repeat", LoopBlock("repeat", [task], 2))
        fork = WorkflowNodeItem(
            "pair",
            ParallelBlock(
                "pair", [ParallelBranch("one", [task]), ParallelBranch("two", [_item("step")])]
            ),
        )
        for node in (root, loop, fork):
            self.addCleanup(node.deleteLater)
        for palette in (DARK_COLORS, LIGHT_COLORS):
            self.app.setPalette(build_palette(palette))
            style = subworkflow_colors()
            self.assertNotEqual(style.surface, canvas_colors().surface)
            for node in (root, loop, fork):
                with self.subTest(theme=palette.window, parent=node.node_id):
                    rect = node.card_layouts["sub"].header
                    image = _render(node).copy(rect.toAlignedRect())
                    self.assertEqual(style.surface, image.pixelColor(8, image.height() // 2))
                    # Both symbols remain visible, even in the narrower parallel lane.
                    for center in (25, image.width() - 20):
                        self.assertTrue(
                            any(
                                image.pixelColor(x, y) == style.accent
                                for x in range(center - 10, center + 10)
                                for y in range(image.height() // 2 - 11, image.height() // 2 + 11)
                            )
                        )
                    tip = node.tooltip_at(rect.center())
                    self.assertIn(task.name, tip)
                    self.assertIn("双击进入子流程", tip)
                    self.assertFalse(node.fold_toggle_rect(task.uuid).isValid())
            step_rect = fork.card_layouts["step"].header.toAlignedRect()
            self.assertEqual(
                canvas_colors().surface, _render(fork).copy(step_rect).pixelColor(8, 29)
            )

    def test_only_the_hovered_card_changes_in_both_themes(self) -> None:
        self.addCleanup(self.app.setPalette, self.app.palette())
        changes = []
        self.canvas.sequence_changed.connect(lambda: changes.append(True))
        for palette in (DARK_COLORS, LIGHT_COLORS):
            with self.subTest(palette=palette.accent):
                self.app.setPalette(build_palette(palette))
                QTest.mouseMove(self.view.viewport(), QPoint(3, 3))
                self.hover.setCurrentTime(self.hover.duration())
                normal = _render(self.node)
                for uid in ("a", "b", "task"):
                    frame = self._highlight(self.cards[uid].header)
                    for key, card in self.cards.items():
                        rect = card.header.toAlignedRect()
                        self.assertEqual(key == uid, normal.copy(rect) != frame.copy(rect), key)
                self._move(self.cards["task"].header.bottomRight() + QPointF(5, 5))
                self.hover.setCurrentTime(self.hover.duration())
                self.assertEqual(normal, _render(self.node))
        self.assertFalse(self.canvas.selected_entry_ids())
        self.assertFalse(self.canvas._undo_stack.canUndo())
        self.assertFalse(changes)

    def test_titles_and_joins_trace_their_container_but_branch_traces_only_one_lane(self) -> None:
        normal = _render(self.node)
        fork = self.node._parallels["fork"]
        loop = self.node._loops["loop"]
        for container in (loop, fork):
            title = self._highlight(container.header)
            self.assertNotEqual(normal, title)
            self.assertEqual(title, self._highlight(container.footer))
            footer = container.footer.toAlignedRect()
            self.assertNotEqual(normal.copy(footer), title.copy(footer))
            child = self.cards["a"].header.toAlignedRect()
            self.assertEqual(normal.copy(child), title.copy(child))

        label, _, _ = self.node._parallel_branch_label(1, fork.entry.branches[1])
        branch = self._highlight(label)
        self.assertIn("双击进入分支", self.node.toolTip())
        for index, lane in enumerate(fork.lanes):
            rail = QRectF(lane.center_x - 3, fork.lane_bottom - 10, 6, 8).toAlignedRect()
            self.assertEqual(index == 1, normal.copy(rail) != branch.copy(rail))
        self.assertEqual(
            normal.copy(loop.bounds.toAlignedRect()), branch.copy(loop.bounds.toAlignedRect())
        )

    def test_reversing_a_transition_keeps_partial_brightness_and_stops_on_leave(self) -> None:
        a, b = (self.cards[key].header.center() for key in ("a", "b"))
        self._move(a)
        self.hover.setCurrentTime(32)
        before = self.hover.level("a")
        self.assertTrue(0 < before < 1)
        self.hover.pause()
        self._move(a + QPointF(3, 1))
        self.assertEqual(32, self.hover.currentTime())
        self._move(b)
        self.assertAlmostEqual(before, self.hover.level("a"))
        self.hover.setCurrentTime(32)
        self.assertTrue(0 < self.hover.level("a") < before)
        self.assertTrue(0 < self.hover.level("b") < 1)
        self._move(a)
        self.hover.setCurrentTime(self.hover.duration())
        self.assertEqual((1, 0), (self.hover.level("a"), self.hover.level("b")))
        QTest.mouseMove(self.view.viewport(), QPoint(3, 3))
        self.hover.setCurrentTime(32)
        self.assertTrue(0 < self.hover.level("a") < 1)
        self.hover.setCurrentTime(self.hover.duration())
        self.assertEqual(0, self.hover.level("a"))
        self.assertEqual(QAbstractAnimation.State.Stopped, self.hover.state())

    def test_inline_plus_folding_and_drag_clear_stale_feedback(self) -> None:
        loop = self.node._loops["loop"]
        self._highlight(self.cards["a"].header)
        self._move(QPointF(loop.center_x, loop.marker_y(1)))
        self.hover.setCurrentTime(self.hover.duration())
        self.assertEqual(InsertionTarget(1, "loop"), self.node.hovered_insert_target)
        self.assertEqual(0, self.hover.level("a"))
        self.assertTrue(self.canvas.toggle_container("loop"))
        self.assertIsNone(self.node.hovered_insert_target)
        self.assertNotIn("a", self.node._layout.cards)
        header = self.node._layout.cards["loop"].header
        self._highlight(header)
        self.assertEqual(1, self.hover.level("loop"))
        pos = self.view.mapFromScene(self.node.mapToScene(header.center()))
        QTest.mousePress(self.view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.mouseMove(self.view.viewport(), pos + QPoint(25, 0))
        self.assertTrue(self.node.is_dragging)
        self.assertEqual(0, self.hover.level("loop"))
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        QTest.mouseRelease(self.view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        self.assertFalse(self.node.is_dragging)

    def test_rebuilding_a_scene_disposes_of_inflight_animation(self) -> None:
        self._move(self.cards["task"].header.center())
        self.assertEqual(QAbstractAnimation.State.Running, self.hover.state())
        self.canvas.render_entries([_fork()])
        self.assertFalse(isValid(self.hover))
        self.assertIsNone(self.canvas._node_items["fork"]._hover.target)

    def test_zoomed_cache_tile_includes_partially_visible_rows_and_markers(self) -> None:
        self._highlight(self.cards["b"].header)

        def tile() -> QImage:
            image = QImage(450, 210, QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(1.5)
            image.fill(Qt.GlobalColor.transparent)
            with QPainter(image) as painter:
                painter.scale(1.25, 1.25)
                painter.translate(-self.cards["a"].header.center())
                self.node.paint(painter, QStyleOptionGraphicsItem())
            return image

        clipped = tile()
        with patch(
            "src.gui.views.workflow_canvas.items._paint_window",
            return_value=self.node.boundingRect(),
        ):
            self.assertEqual(tile(), clipped)

    def test_highlight_preserves_error_selection_running_rim_and_status_badge(self) -> None:
        item = _item("action")
        item.status = SequenceItemStatus.RUNNING
        entries = (item, SubworkflowBlock("task", "回位", [item]))
        for entry, conflict in product(entries, (True, False)):
            with self.subTest(entry=entry.uuid, conflict=conflict):
                node = WorkflowNodeItem(
                    entry.uuid,
                    entry,
                    editing_enabled=False,
                    conflict_hints={entry.uuid: "资源冲突"} if conflict else None,
                )
                self.addCleanup(node.deleteLater)
                node.setSelected(conflict)
                node._execution_pulse.pause()
                # At the pulse peak the rim covers a whole pixel, without
                # antialiasing blending the (deliberately changing) fill.
                node._execution_pulse.setCurrentTime(node._execution_pulse.duration() // 2)
                before = _render(node)
                node._update_hover(node.boundingRect().center())
                self.assertEqual(Qt.CursorShape.PointingHandCursor, node.cursor().shape())
                node._hover.setCurrentTime(node._hover.duration())
                after = _render(node)
                self.assertNotEqual(before, after)
                y = after.height() // 2
                if isinstance(entry, SequenceItem):
                    self.assertEqual(
                        STATUS_COLORS[item.status], after.pixelColor(after.width() - 63, y)
                    )
                if conflict:
                    self.assertEqual("资源冲突", node.toolTip())
                    self.assertEqual(
                        STATUS_COLORS[SequenceItemStatus.FAILED], after.pixelColor(1, y)
                    )
                    self.assertEqual(canvas_colors().accent, after.pixelColor(4, y))
                else:
                    self.assertEqual(STATUS_COLORS[item.status], after.pixelColor(0, y))
