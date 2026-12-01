"""Geometry for upright tube racks in one arm's base frame (metres/radians)."""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, sin, radians, isfinite


@dataclass(frozen=True)
class RackGeometry:
    arm: str
    rows: int
    columns: int
    row_pitch_mm: float
    column_pitch_mm: float
    origin: tuple[float, ...]
    row_direction_deg: float
    column_direction_deg: float
    clearance_mm: float

    def __post_init__(self) -> None:
        if self.arm not in {"left", "right"}:
            raise ValueError("试管架必须指定 left 或 right 臂")
        for count in (self.rows, self.columns):
            if type(count) is not int or not 1 <= count <= 100:
                raise ValueError("行列数必须是 1–100 的整数")
        if len(self.origin) != 6:
            raise ValueError("首孔必须是六维笛卡尔位姿")
        for value in (
            *self.origin,
            self.row_direction_deg,
            self.column_direction_deg,
            self.row_pitch_mm,
            self.column_pitch_mm,
            self.clearance_mm,
        ):
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError("试管架几何参数必须是有限数值")
        if min(self.row_pitch_mm, self.column_pitch_mm, self.clearance_mm) <= 0:
            raise ValueError("孔距和接近高度必须为正")
        if abs(cos(radians(self.row_direction_deg - self.column_direction_deg))) > 0.035:
            raise ValueError("行列方向不垂直（允许误差 2°）")

    def _offset_xy(self, index: int) -> tuple[float, float]:
        if not 0 <= index < self.rows * self.columns:
            raise ValueError("孔位超出试管架范围")
        row, column = divmod(index, self.columns)
        x = y = 0.0
        for distance, angle in (
            (row * self.row_pitch_mm, self.row_direction_deg),
            (column * self.column_pitch_mm, self.column_direction_deg),
        ):
            x += distance * cos(radians(angle)) / 1000
            y += distance * sin(radians(angle)) / 1000
        return x, y

    def pose(self, index: int, *, above: bool) -> list[float]:
        dx, dy = self._offset_xy(index)
        x, y, z, *orientation = self.origin
        return [x + dx, y + dy, z + (self.clearance_mm / 1000 if above else 0), *orientation]


@dataclass(frozen=True)
class FramedRackGeometry(RackGeometry):
    frame_id: str
    transform: tuple[tuple[float, ...], ...]

    def pose(self, index: int, *, above: bool) -> list[float]:
        dx, dy = self._offset_xy(index)
        xyz = [
            self.origin[i] + axis[0] * dx + axis[1] * dy
            for i, axis in enumerate(self.transform[:3])
        ]
        if above:
            xyz[2] += self.clearance_mm / 1000
        return [*xyz, *self.origin[3:]]
