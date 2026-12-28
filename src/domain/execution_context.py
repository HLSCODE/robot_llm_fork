from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
import time
from threading import RLock
from typing import Any

from .arm_names import normalize_arm_name


@dataclass
class VisionRelocalizationState:
    station_id: str
    arm: str
    marker_pose: list[list[float]]
    camera_name: str = ""
    image_path: str = ""
    timestamp: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class VisionBranch:
    initial: dict[tuple[str, str], VisionRelocalizationState]
    changes: dict[tuple[str, str], VisionRelocalizationState] = field(default_factory=dict)


class ExecutionContext:
    """Per-run state shared by actions in one sequence execution."""

    def __init__(self) -> None:
        self._vision_states: dict[tuple[str, str], VisionRelocalizationState] = {}
        self._lock = RLock()
        self._branch: ContextVar[VisionBranch | None] = ContextVar("vision_branch", default=None)

    def fork(self) -> VisionBranch:
        """Called by the parent before dispatch, including for nested forks."""
        parent = self._branch.get()
        if parent is not None:
            return VisionBranch(deepcopy(parent.initial | parent.changes))
        with self._lock:
            return VisionBranch(deepcopy(self._vision_states))

    @contextmanager
    def use_branch(self, branch: VisionBranch) -> Iterator[None]:
        token = self._branch.set(branch)
        try:
            yield
        finally:
            self._branch.reset(token)

    def merge(self, branch: VisionBranch) -> None:
        for state in branch.changes.values():
            self.set_vision_state(state)

    def set_vision_state(self, state: VisionRelocalizationState) -> None:
        key = (state.station_id, normalize_arm_name(state.arm))
        if (branch := self._branch.get()) is not None:
            branch.changes[key] = state
            return
        with self._lock:
            self._vision_states[key] = state

    def get_vision_state(self, station_id: str, arm: str) -> VisionRelocalizationState | None:
        key = station_id, normalize_arm_name(arm)
        if (branch := self._branch.get()) is not None:
            return branch.changes.get(key, branch.initial.get(key))
        with self._lock:
            return self._vision_states.get(key)

    def clear(self) -> None:
        with self._lock:
            self._vision_states.clear()
