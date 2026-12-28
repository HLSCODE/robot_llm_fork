"""Paint a proposed drop in the foreground, never in the interactive scene."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QGraphicsView, QStyleOptionGraphicsItem, QWidget

from .items import StartEndItem, WorkflowNodeItem
from .layout import CardLayout, LoopLayout, ParallelLayout, stack_rows
from .reflow import PreviewCards, ReflowFrame, blend_rect
from .tokens import (
    CANVAS_MARGIN,
    MOVE_HIGHLIGHT_MS,
    MOVE_PREVIEW_DELAY_MS,
    MOVE_REFLOW_MS,
    MOVE_RETARGET_DELAY_MS,
    NODE_GAP,
    NODE_RADIUS,
    canvas_colors,
)


@dataclass(frozen=True, slots=True)
class _Row:
    item: WorkflowNodeItem | StartEndItem
    origin: QRectF
    destination: QRectF
    original_cards: Mapping[str, CardLayout]

    def position_at(self, frame: ReflowFrame) -> QRectF:
        return blend_rect(self.origin, self.destination, frame.phase)


@dataclass(frozen=True, slots=True)
class Destination:
    header: QRectF
    bounds: QRectF
    footer: QRectF | None
    conflict: bool


def _axis_offset(
    low: float,
    high: float,
    space: int,
    scroll: int,
    first: float,
    last: float,
) -> int:
    """Predict Qt's alignment, revealing a distant drop in an unequal branch."""
    if high - low <= space:
        return int((space - high - low) / 2)
    if last < scroll or first > scroll + space:
        scroll = round((first + last - space) / 2)
    return -max(round(low), min(scroll, round(high) - space))


def _projection_offset(view: QGraphicsView, rows: Sequence[QRectF], focus: QRectF) -> QPointF:
    """Align the preview without changing the live scrollbars or target geometry."""
    # Just after fitInView the old scrollbars can still occupy viewport space.
    size = view.maximumViewportSize()
    width = max(row.width() for row in rows) + 2 * CANVAS_MARGIN
    height = rows[-1].bottom() + CANVAS_MARGIN
    bounds = view.transform().mapRect(QRectF(rows[0].center().x() - width / 2, 0, width, height))
    target = view.transform().mapRect(focus)
    horizontal, vertical = view.horizontalScrollBar(), view.verticalScrollBar()
    dx = _axis_offset(
        bounds.left(),
        bounds.right(),
        size.width(),
        horizontal.value(),
        target.left(),
        target.right(),
    )
    dy = _axis_offset(
        bounds.top(),
        bounds.bottom(),
        size.height(),
        vertical.value(),
        target.top(),
        target.bottom(),
    )
    return view.mapToScene(dx, dy)


class MovePreview(QVariantAnimation):
    """A single dwell timer and animation clock per canvas, including multi-drag."""

    def __init__(self, viewport: QWidget) -> None:
        super().__init__(viewport)
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.setStartValue(0.0)
        self.setEndValue(1.0)
        self.setDuration(MOVE_HIGHLIGHT_MS)
        self._rows: list[_Row] = []
        self._moving: frozenset[str] = frozenset()
        self._marker = QRectF()
        self._group = QRectF()
        self.destinations: dict[str, Destination] = {}
        self.valueChanged.connect(self._refresh)

    def _refresh(self) -> None:
        viewport = self.parent()
        if isinstance(viewport, QWidget):
            viewport.update()

    @property
    def has_layout(self) -> bool:
        return bool(self._rows)

    def retarget(self) -> None:
        """Keep the visible geometry until the next insertion slot settles."""
        self.stop()
        self.destinations.clear()
        self.delay.start(MOVE_RETARGET_DELAY_MS if self._rows else MOVE_PREVIEW_DELAY_MS)
        if self._rows:
            self._refresh()

    def clear(self) -> None:
        self.delay.stop()
        self.stop()
        if self._rows:
            self._rows.clear()
            self.destinations.clear()
            self._moving = frozenset()
            self._refresh()

    def show_move(
        self,
        original: Mapping[str, WorkflowNodeItem],
        proposed: Sequence[WorkflowNodeItem],
        endpoints: tuple[StartEndItem, StartEndItem],
        moving: tuple[str, ...],
        marker: QPointF,
        view: QGraphicsView,
    ) -> None:
        # An interrupted animation starts from what the user sees, not from
        # the original document. Only keep geometry, never another scene.
        previous = {
            row.item.node_id if isinstance(row.item, WorkflowNodeItem) else row.item: row
            for row in self._rows
        }
        frame = self.frame()
        self.clear()
        self._moving = frozenset(moving)
        start, end = endpoints
        items = (start, *proposed, end)
        rows = stack_rows([item.boundingRect() for item in items])
        self._group = QRectF()
        for node, row in zip(proposed, rows[1:-1], strict=True):
            for uid, card in node.card_layouts.items():
                if uid in self._moving:
                    self._group = self._group.united(card.bounds.translated(row.topLeft()))
        offset = _projection_offset(view, rows, self._group)
        for item, row in zip(items, rows, strict=True):
            row.translate(offset)
            before: Mapping[str, CardLayout] = {}
            if isinstance(item, WorkflowNodeItem):
                source = original.get(item.node_id)
                prior = previous.get(item.node_id)
                if source is None or item.node_id in self._moving:
                    origin = row
                elif prior is not None and isinstance(prior.item, WorkflowNodeItem):
                    origin = prior.position_at(frame)
                    if prior.original_cards or prior.item is not item:
                        before = frame.project(prior.original_cards, prior.item.card_layouts)
                else:
                    origin = source.sceneBoundingRect()
                    if source is not item:
                        before = source.card_layouts
                for uid, card in item.card_layouts.items():
                    if uid not in self._moving:
                        continue
                    footer = None
                    if isinstance(card, (LoopLayout, ParallelLayout)) and not card.collapsed:
                        footer = card.footer.translated(row.topLeft())
                    self.destinations[uid] = Destination(
                        card.header.translated(row.topLeft()),
                        card.bounds.translated(row.topLeft()),
                        footer,
                        item.has_conflict(uid),
                    )
            else:
                prior = previous.get(item)
                origin = prior.position_at(frame) if prior else item.sceneBoundingRect()
            self._rows.append(_Row(item, origin, row, before))
        self._marker = QRectF(marker.x() - 24, marker.y() - 5, 48, 10)
        self._group.translate(offset)
        self._group.adjust(-14, -18, 14, 18)
        self.start()
        self._refresh()

    def frame(self) -> ReflowFrame:
        progress = min(1.0, self.currentTime() / MOVE_REFLOW_MS)
        return ReflowFrame(self._moving, 1.0 - (1.0 - progress) ** 3)

    def paint(self, painter: QPainter, exposed: QRectF) -> None:
        if not self._rows:
            return
        colors = canvas_colors()
        painter.save()
        painter.fillRect(exposed, colors.canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = self.frame()
        # Reveal the cards through the expanding insertion gap. No text or
        # branch can pass through its neighbours while they are moving away.
        opening = blend_rect(self._marker, self._group, frame.phase)
        previous: QPointF | None = None
        for row in self._rows:
            rect = row.position_at(frame)
            top = QPointF(rect.center().x(), rect.top())
            if previous is not None and previous.y() < top.y():
                painter.setPen(QPen(colors.edge, 2))
                painter.drawLine(previous, top)
                midpoint = (previous + top) / 2
                if previous.y() < exposed.bottom() and top.y() > exposed.top():
                    WorkflowNodeItem.paint_gap_marker(
                        painter, midpoint.x(), previous.y(), top.y(), NODE_GAP, colors.accent
                    )
            previous = QPointF(top.x(), rect.bottom())
            if not exposed.intersects(rect):
                continue
            painter.save()
            painter.translate(rect.topLeft())
            item = row.item
            if isinstance(item, StartEndItem):
                item.paint(painter, QStyleOptionGraphicsItem())
            else:
                if item.node_id in self._moving:
                    painter.setOpacity(frame.opacity)
                    painter.setClipRect(
                        opening.translated(-rect.topLeft()), Qt.ClipOperation.IntersectClip
                    )
                layouts = frame.project(row.original_cards, item.card_layouts)
                item.paint_preview(
                    painter,
                    PreviewCards(
                        layouts,
                        self._moving,
                        frame.opacity,
                        opening.translated(-rect.topLeft()),
                        exposed.translated(-rect.topLeft()),
                    ),
                )
            painter.restore()
        painter.setClipRect(opening, Qt.ClipOperation.IntersectClip)
        for destination in self.destinations.values():
            self._highlight(painter, destination, colors.accent)
        painter.restore()

    def _highlight(
        self,
        painter: QPainter,
        destination: Destination,
        accent: QColor,
    ) -> None:
        remaining = 1.0 - self.currentTime() / self.duration()
        halo = QColor(accent)
        halo.setAlphaF(0.16 * remaining)
        spread = 4 + 7 * remaining
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        rect = destination.header
        painter.drawRoundedRect(
            rect.adjusted(-spread, -spread, spread, spread),
            NODE_RADIUS + spread,
            NODE_RADIUS + spread,
        )
        tint = QColor(accent)
        tint.setAlphaF(0.10 + remaining * 0.14)
        painter.setBrush(tint)
        pen = QPen(accent, 2.3, Qt.PenStyle.DashLine)
        pen.setDashPattern([3.0, 2.0])
        pen.setDashOffset(5 * remaining * remaining)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        # Leave the red outer border visible when a branch would conflict.
        border = rect.adjusted(4, 4, -4, -4) if destination.conflict else rect
        painter.drawRoundedRect(border, NODE_RADIUS, NODE_RADIUS)
        if destination.footer is not None:
            # Either end of a tall block may be beyond the visible viewport.
            painter.drawRoundedRect(destination.footer, 18, 18)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            edge = QColor(accent)
            edge.setAlphaF(0.62)
            pen.setColor(edge)
            pen.setWidthF(1.5)
            painter.setPen(pen)
            painter.drawRoundedRect(destination.bounds.adjusted(-6, -6, 6, 6), 14, 14)
