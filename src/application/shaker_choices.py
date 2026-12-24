"""Form choices from the same profile snapshot used for physical transfers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..domain.holes import AUTO_SHAKER_HOLE, REMOTE_SHAKER_HOLE

if TYPE_CHECKING:
    from ..execution.handlers.shaker import ShakerStation


def _distinct_labels(choices: list[tuple[str, str]]) -> list[tuple[str, str]]:
    counts = Counter(label for _, label in choices)
    return [
        (key, f"{label} · {key}" if counts[label] > 1 and label != key else label)
        for key, label in choices
    ]


@dataclass(frozen=True, slots=True)
class ShakerChoices:
    _stations: Mapping[str, ShakerStation]
    load_error: str = ""

    def stations(self) -> list[tuple[str, str]]:
        choices = []
        for key, station in self._stations.items():
            arm = "左臂" if station.arm.value == "left" else "右臂"
            choices.append((key, f"{station.label or key}（{arm}）"))
        return _distinct_labels(choices)

    def arm_for(self, station_id: str) -> str:
        station = self._stations.get(station_id)
        return station.arm.value if station else ""

    def taught_holes(self, station_id: str) -> list[tuple[str, str]]:
        station = self._stations.get(station_id)
        if not station:
            return []
        choices = []
        for key, hole in station.holes.items():
            coordinate = hole.coordinate_for(key)
            label = hole.label or coordinate or key
            if coordinate and coordinate != label:
                label = f"{coordinate} · {label}"
            choices.append((key, label))
        return _distinct_labels(choices)

    def holes(self, station_id: str) -> list[tuple[str, str]]:
        station = self._stations.get(station_id)
        if not station:
            return []
        choices = self.taught_holes(station_id)
        choices.append((AUTO_SHAKER_HOLE, "自动选择孔位"))
        coordinates = Counter(hole.coordinate_for(key) for key, hole in station.holes.items())
        # A remote-only selection needs at least one unambiguous TCP coordinate.
        if any(key and count == 1 for key, count in coordinates.items()):
            choices.append((REMOTE_SHAKER_HOLE, "由远程调用指定"))
        return _distinct_labels(choices)
