"""Geometry for one frame of a proposed move. The hit-test layout never changes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from PySide6.QtCore import QRectF

from ....domain.models import SequenceEntry
from .layout import BranchLayout, CardLayout, LoopLayout, ParallelLayout


def blend_rect(before: QRectF, after: QRectF, phase: float) -> QRectF:
    return QRectF(
        before.topLeft() + (after.topLeft() - before.topLeft()) * phase,
        before.bottomRight() + (after.bottomRight() - before.bottomRight()) * phase,
    )


@dataclass(frozen=True, slots=True)
class PreviewCards:
    layouts: Mapping[str, CardLayout]
    moving: frozenset[str]
    opacity: float
    opening: QRectF
    visible: QRectF


@dataclass(frozen=True, slots=True)
class ReflowFrame:
    """Moved cards appear at the destination; their neighbours make room."""

    moving: frozenset[str]
    phase: float

    @property
    def opacity(self) -> float:
        # A faint silhouette is visible immediately, even for a tall container.
        return 0.24 + 0.76 * self.phase**2

    def project(
        self,
        before: Mapping[str, CardLayout],
        after: Mapping[str, CardLayout],
    ) -> Mapping[str, CardLayout]:
        if self.phase >= 1.0 or not before:
            return after
        cards: dict[str, CardLayout] = {}

        def rows(entries: Sequence[SequenceEntry]) -> tuple[QRectF, ...]:
            return tuple(cards[entry.uuid].bounds for entry in entries)

        # WorkflowLayout visits children first. Reuse the interpolated bounds
        # for their parent's connectors, including a loop inside a branch.
        for uid, new in after.items():
            old = before.get(uid)
            if (
                old is None
                or uid in self.moving
                or not self.moving.isdisjoint(new.path)
                or (type(new) is CardLayout and old.bounds == new.bounds)
            ):
                cards[uid] = new
                continue
            bounds = blend_rect(old.bounds, new.bounds, self.phase)
            header = blend_rect(old.header, new.header, self.phase)
            if isinstance(new, LoopLayout) and isinstance(old, LoopLayout):
                cards[uid] = replace(
                    new,
                    bounds=bounds,
                    header=header,
                    footer=blend_rect(old.footer, new.footer, self.phase),
                    rows=() if new.collapsed else rows(new.entry.items),
                )
            elif isinstance(new, ParallelLayout) and isinstance(old, ParallelLayout):
                lanes = tuple(
                    BranchLayout(
                        a.left + (b.left - a.left) * self.phase,
                        a.width + (b.width - a.width) * self.phase,
                        a.body_top + (b.body_top - a.body_top) * self.phase,
                        rows(new.entry.branches[index].items),
                    )
                    for index, (a, b) in enumerate(zip(old.lanes, new.lanes, strict=True))
                )
                cards[uid] = replace(
                    new,
                    bounds=bounds,
                    header=header,
                    lanes=lanes,
                    footer=blend_rect(old.footer, new.footer, self.phase),
                )
            else:
                cards[uid] = replace(new, bounds=bounds, header=header)
        return cards
