"""Short, event-driven hover transitions for the workflow canvas."""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QVariantAnimation
from PySide6.QtWidgets import QGraphicsObject

from .placements import InsertionTarget
from .tokens import HOVER_TRANSITION_MS

# Card UUID, (parallel UUID, visible branch index), or an insertion marker.
# Nothing here outlives the layout in which the hit was tested.
type HoverTarget = str | tuple[str, int] | InsertionTarget


class HoverTransition(QVariantAnimation):
    """Cross-fade the painted regions of one graphics item on a single clock."""

    def __init__(self, owner: QGraphicsObject) -> None:
        super().__init__(owner)
        self.target: HoverTarget | None = None
        self._initial: dict[HoverTarget, float] = {}
        self._levels: dict[HoverTarget, float] = {}
        self.setDuration(HOVER_TRANSITION_MS)
        self.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.setStartValue(0.0)
        self.setEndValue(1.0)
        self.valueChanged.connect(self._advance)

    def level(self, target: HoverTarget) -> float:
        return self._levels.get(target, 0.0)

    def move_to(self, target: HoverTarget | None) -> None:
        if self.target == target:
            return
        self.stop()
        self.target = target
        # Start from what is actually visible, including a partly faded target
        # if the pointer changes direction before the transition finishes.
        self._initial = self._levels
        if target is not None or self._initial:
            self.start()

    def clear(self) -> None:
        """Drop all feedback immediately before a drag or layout change."""
        self.stop()
        self.target = None
        self._initial = {}
        self._levels = {}

    def _advance(self, value: float) -> None:
        self._levels = {
            key: level * (1.0 - value)
            for key, level in self._initial.items()
            if level * (1.0 - value) > 1.0 / 255
        }
        if self.target is not None:
            self._levels[self.target] = self.level(self.target) + value
        owner = self.parent()
        if isinstance(owner, QGraphicsObject):
            owner.update()
