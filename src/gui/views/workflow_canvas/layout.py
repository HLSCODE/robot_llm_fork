"""Measure control-flow trees, then place visible cards in graphics-item coordinates."""

from __future__ import annotations

from collections.abc import Callable, Sequence, Set
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF

from ....domain.models import LoopBlock, ParallelBlock, SequenceEntry
from .placements import InsertionTarget
from .tokens import (
    CANVAS_MARGIN,
    LOOP_CHILD_GAP,
    LOOP_FOOTER_HEIGHT,
    LOOP_FOOTER_WIDTH,
    LOOP_HEADER_HEIGHT,
    LOOP_NODE_WIDTH,
    LOOP_SECTION_GAP,
    NODE_GAP,
    NODE_HEIGHT,
    NODE_WIDTH,
    PARALLEL_BODY_TOP,
    PARALLEL_BRANCH_GAP,
    PARALLEL_BRANCH_PADDING,
    PARALLEL_BRANCH_TOP,
    PARALLEL_BRANCH_WIDTH,
    PARALLEL_CHILD_GAP,
    PARALLEL_CHILD_HEIGHT,
    PARALLEL_FOOTER_HEIGHT,
    PARALLEL_HEADER_HEIGHT,
    PARALLEL_SECTION_GAP,
)

_EMPTY_LOOP_HEIGHT = 44.0
_BRANCH_CARD_WIDTH = PARALLEL_BRANCH_WIDTH - 2 * 8.0
_BRANCH_LOOP_WIDTH = _BRANCH_CARD_WIDTH + 2 * 72.0
_RETURN_PATH_MARGIN = 36.0


@dataclass(frozen=True, slots=True)
class _Size:
    width: float
    height: float
    expanded_height: float
    header_width: float
    lanes: tuple[float, ...] = ()


@dataclass(frozen=True, slots=True)
class CardLayout:
    entry: SequenceEntry
    path: tuple[str, ...]
    bounds: QRectF
    header: QRectF

    @property
    def center_x(self) -> float:
        return self.bounds.center().x()

    @property
    def top(self) -> float:
        return self.bounds.top()


@dataclass(frozen=True, slots=True)
class LoopLayout(CardLayout):
    entry: LoopBlock
    collapsed: bool
    footer: QRectF
    rows: tuple[QRectF, ...]

    @property
    def loop(self) -> LoopBlock:
        return self.entry

    def child_rect(self, index: int) -> QRectF:
        if not self.rows:
            return QRectF(
                self.header.left(), self.header.bottom() + LOOP_SECTION_GAP,
                self.header.width(), _EMPTY_LOOP_HEIGHT,
            )
        return self.rows[index]

    def marker_y(self, index: int) -> float:
        if index == 0:
            return self.header.bottom() + LOOP_SECTION_GAP / 2
        if index == len(self.rows):
            return self.footer.top() - LOOP_SECTION_GAP / 2
        return self.rows[index].top() - LOOP_CHILD_GAP / 2


@dataclass(frozen=True, slots=True)
class BranchLayout:
    left: float
    width: float
    body_top: float
    rows: tuple[QRectF, ...]

    @property
    def center_x(self) -> float:
        return self.left + self.width / 2

    def marker_y(self, index: int) -> float:
        if index == 0:
            return self.body_top - PARALLEL_CHILD_GAP / 2
        return self.rows[index - 1].bottom() + PARALLEL_CHILD_GAP / 2


@dataclass(frozen=True, slots=True)
class ParallelLayout(CardLayout):
    entry: ParallelBlock
    collapsed: bool
    footer: QRectF
    lanes: tuple[BranchLayout, ...]

    @property
    def branch_top(self) -> float:
        return self.top + PARALLEL_BRANCH_TOP

    @property
    def lane_bottom(self) -> float:
        return self.footer.top() - PARALLEL_SECTION_GAP

    def branch_at(self, x: float) -> int | None:
        return next(
            (index for index, lane in enumerate(self.lanes) if lane.left <= x <= lane.left + lane.width),
            None,
        )


def _centered(x: float, y: float, width: float, height: float) -> QRectF:
    return QRectF(x - width / 2, y, width, height)


def stack_rows(bounds: Sequence[QRectF]) -> list[QRectF]:
    """Place start, root cards and end identically for the live and proposed flow."""
    center = max(LOOP_NODE_WIDTH, max(rect.width() for rect in bounds)) / 2
    top = CANVAS_MARGIN
    rows = []
    for rect in bounds:
        rows.append(_centered(center, top, rect.width(), rect.height()))
        top += rect.height() + NODE_GAP
    return rows


def _index_at(rows: tuple[QRectF, ...], y: float) -> int:
    return next((i for i, rect in enumerate(rows) if y < rect.center().y()), len(rows))


class WorkflowLayout:
    """One top-level item owns all visible rows, including nested forks and loops."""

    def __init__(
        self,
        root: SequenceEntry,
        collapsed: Set[str],
        header_width: Callable[[ParallelBlock], float],
    ) -> None:
        self.cards: dict[str, CardLayout] = {}
        self.loops: dict[str, LoopLayout] = {}
        self.parallels: dict[str, ParallelLayout] = {}
        self._sizes: dict[str, _Size] = {}
        self._collapsed = collapsed
        size = self._measure(root, NODE_WIDTH, header_width)
        self.expanded_height = size.expanded_height
        self.bounds = self._place(root, (), size.width / 2, 0.0)
        self._sizes.clear()

    def _measure(
        self, entry: SequenceEntry, card_width: float, header_width: Callable[[ParallelBlock], float],
    ) -> _Size:
        """Measure from leaves upward. Saving must ignore folds, even in shorter lanes."""
        folded = entry.uuid in self._collapsed
        if isinstance(entry, LoopBlock):
            children = [self._measure(child, card_width, header_width) for child in entry.items]
            width = LOOP_NODE_WIDTH if card_width == NODE_WIDTH else _BRANCH_LOOP_WIDTH
            fixed = LOOP_HEADER_HEIGHT + 2 * LOOP_SECTION_GAP + LOOP_FOOTER_HEIGHT
            if children:
                width = max(width, max(child.width for child in children) + 2 * _RETURN_PATH_MARGIN)
                fixed += (len(children) - 1) * LOOP_CHILD_GAP
            else:
                fixed += _EMPTY_LOOP_HEIGHT
            size = _Size(
                card_width if folded else width,
                LOOP_HEADER_HEIGHT if folded else fixed + sum(child.height for child in children),
                fixed + sum(child.expanded_height for child in children),
                card_width,
            )
        elif isinstance(entry, ParallelBlock):
            widths: list[float] = []
            height = expanded = PARALLEL_CHILD_HEIGHT + PARALLEL_CHILD_GAP
            for branch in entry.branches:
                rows = [self._measure(child, _BRANCH_CARD_WIDTH, header_width) for child in branch.items]
                widths.append(max([PARALLEL_BRANCH_WIDTH, *(row.width for row in rows)]))
                height = max(height, sum(row.height + PARALLEL_CHILD_GAP for row in rows))
                expanded = max(expanded, sum(row.expanded_height + PARALLEL_CHILD_GAP for row in rows))
            fixed = PARALLEL_BODY_TOP + PARALLEL_SECTION_GAP + PARALLEL_FOOTER_HEIGHT
            width = sum(widths) + max(0, len(widths) - 1) * PARALLEL_BRANCH_GAP + 2 * PARALLEL_BRANCH_PADDING
            title_width = header_width(entry)
            size = _Size(
                title_width if folded else max(width, title_width),
                PARALLEL_HEADER_HEIGHT if folded else fixed + height,
                fixed + expanded,
                title_width,
                tuple(widths),
            )
        else:
            size = _Size(card_width, NODE_HEIGHT, NODE_HEIGHT, card_width)
        self._sizes[entry.uuid] = size
        return size

    def _rows(
        self, entries: list[SequenceEntry], path: tuple[str, ...], x: float, top: float, gap: float,
    ) -> tuple[QRectF, ...]:
        rows: list[QRectF] = []
        for entry in entries:
            row = self._place(entry, path, x, top)
            rows.append(row)
            top = row.bottom() + gap
        return tuple(rows)

    def _place(
        self, entry: SequenceEntry, path: tuple[str, ...], x: float, top: float,
    ) -> QRectF:
        size = self._sizes[entry.uuid]
        bounds = _centered(x, top, size.width, size.height)
        folded = entry.uuid in self._collapsed
        card: CardLayout
        if isinstance(entry, LoopBlock):
            header = _centered(x, top, size.header_width, LOOP_HEADER_HEIGHT)
            footer = _centered(
                x, bounds.bottom() - LOOP_FOOTER_HEIGHT, LOOP_FOOTER_WIDTH, LOOP_FOOTER_HEIGHT,
            )
            rows = () if folded else self._rows(
                entry.items, (*path, entry.uuid), x, header.bottom() + LOOP_SECTION_GAP, LOOP_CHILD_GAP,
            )
            card = LoopLayout(entry, path, bounds, header, folded, footer, rows)
            self.loops[entry.uuid] = card
        elif isinstance(entry, ParallelBlock):
            header = _centered(x, top, size.header_width, PARALLEL_HEADER_HEIGHT)
            footer = _centered(
                x, bounds.bottom() - PARALLEL_FOOTER_HEIGHT, LOOP_FOOTER_WIDTH, PARALLEL_FOOTER_HEIGHT,
            )
            lanes = []
            if not folded:
                left = bounds.left() + PARALLEL_BRANCH_PADDING
                body_top = top + PARALLEL_BODY_TOP
                for branch, width in zip(entry.branches, size.lanes, strict=True):
                    rows = self._rows(
                        branch.items, (*path, entry.uuid, branch.branch_id),
                        left + width / 2, body_top, PARALLEL_CHILD_GAP,
                    )
                    lanes.append(BranchLayout(left, width, body_top, rows))
                    left += width + PARALLEL_BRANCH_GAP
            card = ParallelLayout(entry, path, bounds, header, folded, footer, tuple(lanes))
            self.parallels[entry.uuid] = card
        else:
            card = CardLayout(entry, path, bounds, bounds)
        # Register children first so a drop is resolved against the deepest body.
        self.cards[entry.uuid] = card
        return bounds

    def drop_target(self, point: QPointF) -> InsertionTarget | None:
        for card in self.cards.values():
            if not card.bounds.contains(point):
                continue
            if isinstance(card, LoopLayout) and not card.collapsed:
                if card.header.bottom() <= point.y() <= card.footer.top():
                    if abs(point.x() - card.center_x) > card.header.width() / 2:
                        return None
                    return InsertionTarget(_index_at(card.rows, point.y()), card.entry.uuid)
            if isinstance(card, ParallelLayout) and not card.collapsed:
                if card.branch_top <= point.y() <= card.lane_bottom:
                    column = card.branch_at(point.x())
                    if column is None:
                        return None
                    lane = card.lanes[column]
                    return InsertionTarget(
                        _index_at(lane.rows, point.y()), card.entry.uuid,
                        card.entry.branches[column].branch_id,
                    )
        return None

    def marker_at(self, point: QPointF) -> InsertionTarget | None:
        target = self.drop_target(point)
        if target is None or target.container_id is None:
            return None
        if target.branch_id is None:
            loop = self.loops[target.container_id]
            if (
                abs(point.x() - loop.center_x) <= 24
                and abs(point.y() - loop.marker_y(target.index)) <= LOOP_CHILD_GAP / 2
            ):
                return target
            return None
        parallel = self.parallels[target.container_id]
        column = parallel.branch_at(point.x())
        if column is None:
            return None
        lane = parallel.lanes[column]
        offset = point - QPointF(lane.center_x, lane.marker_y(target.index))
        radius = min(20.0, PARALLEL_CHILD_GAP / 2.0)
        return target if QPointF.dotProduct(offset, offset) <= radius**2 else None
