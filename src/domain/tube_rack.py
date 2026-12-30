"""Geometry for profile-local tube racks (metres/radians).

Tube racks are calibrated from four real corner poses. No geometric pitch or
direction assumptions are used for physical targets.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import acos, isfinite, sin, sqrt

from .pose import euler_xyz_to_matrix, matrix_to_euler_xyz


@dataclass(frozen=True, slots=True)
class RackJointCalibration:
    """Original teaching configurations. The geometry already includes the Y offset."""

    corner_joints_deg: tuple[tuple[float, ...], ...]
    world_y_offset_mm: float
    max_velocity_percent: int
    controller_acceleration_percent: int
    entry_joints_deg: tuple[float, ...] = ()
    smooth_approach: bool = False
    pvt_playback: bool = False

    def __post_init__(self) -> None:
        if len(self.corner_joints_deg) != 4:
            raise ValueError("试管架需要四组示教关节角")
        entries = (self.entry_joints_deg,) if self.entry_joints_deg else ()
        for q in (*self.corner_joints_deg, *entries):
            if len(q) != 7 or any(type(x) not in (float, int) or not isfinite(x) for x in q):
                raise ValueError("每个示教构型必须提供七个有限关节角（度）")
        if type(self.world_y_offset_mm) not in (float, int) or not isfinite(self.world_y_offset_mm):
            raise ValueError("试管架世界 Y 修正量无效")
        for ratio in (self.max_velocity_percent, self.controller_acceleration_percent):
            if type(ratio) is not int or not 1 <= ratio <= 100:
                raise ValueError("试管架速度上限和控制器加速度比例须为 1～100 的整数")
        if not isinstance(self.smooth_approach, bool):
            raise ValueError("试管架平滑进架开关 smooth_approach 必须是布尔值")
        if not isinstance(self.pvt_playback, bool):
            raise ValueError("试管架 PVT 回放开关 pvt_playback 必须是布尔值")


@dataclass(frozen=True, slots=True)
class RackSegment:
    """Frozen, prechecked joint samples for one Cartesian line."""

    name: str
    start_deg: tuple[float, ...]
    end_deg: tuple[float, ...]
    points_deg: tuple[tuple[float, ...], ...]
    velocity_percent: int
    acceleration: float
    peak_mm: float
    peak_deg: float
    native_point_count: int | None = None  # Present only for retimed trajectories.
    fmv_hz: int | None = None  # Set only after checking the actual FMV samples.


@dataclass(frozen=True, slots=True)
class RackPlan:
    approach: tuple[RackSegment, ...]
    lower: RackSegment
    lift: RackSegment


def _rotation_quaternion(rx: float, ry: float, rz: float) -> tuple[float, float, float, float]:
    matrix = euler_xyz_to_matrix(rx, ry, rz)
    trace = matrix[0][0] + matrix[1][1] + matrix[2][2]
    if trace > 0:
        scale = sqrt(trace + 1.0) * 2
        return (
            0.25 * scale,
            (matrix[2][1] - matrix[1][2]) / scale,
            (matrix[0][2] - matrix[2][0]) / scale,
            (matrix[1][0] - matrix[0][1]) / scale,
        )
    diagonal = max(range(3), key=lambda index: matrix[index][index])
    if diagonal == 0:
        scale = sqrt(max(1e-15, 1 + matrix[0][0] - matrix[1][1] - matrix[2][2])) * 2
        return (
            (matrix[2][1] - matrix[1][2]) / scale,
            0.25 * scale,
            (matrix[0][1] + matrix[1][0]) / scale,
            (matrix[0][2] + matrix[2][0]) / scale,
        )
    if diagonal == 1:
        scale = sqrt(max(1e-15, 1 - matrix[0][0] + matrix[1][1] - matrix[2][2])) * 2
        return (
            (matrix[0][2] - matrix[2][0]) / scale,
            (matrix[0][1] + matrix[1][0]) / scale,
            0.25 * scale,
            (matrix[1][2] + matrix[2][1]) / scale,
        )
    scale = sqrt(max(1e-15, 1 - matrix[0][0] - matrix[1][1] + matrix[2][2])) * 2
    return (
        (matrix[1][0] - matrix[0][1]) / scale,
        (matrix[0][2] + matrix[2][0]) / scale,
        (matrix[1][2] + matrix[2][1]) / scale,
        0.25 * scale,
    )


def _normalize_quaternion(
    quaternion: tuple[float, ...],
) -> tuple[float, float, float, float]:
    length = sqrt(sum(value * value for value in quaternion))
    normalized = tuple(value / length for value in quaternion)
    return normalized[0], normalized[1], normalized[2], normalized[3]


def _interpolate_rotation(
    first: tuple[float, ...] | list[float],
    second: tuple[float, ...] | list[float],
    fraction: float,
) -> tuple[float, float, float]:
    left = _normalize_quaternion(_rotation_quaternion(*map(float, first[3:6])))
    right: tuple[float, ...] = _normalize_quaternion(_rotation_quaternion(*map(float, second[3:6])))
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    if dot < 0:
        right = tuple(-value for value in right)
        dot = -dot
    result: tuple[float, ...]
    if dot > 0.9995:
        result = _normalize_quaternion(tuple(
            a + fraction * (b - a) for a, b in zip(left, right, strict=True)
        ))
    else:
        angle = acos(max(-1.0, min(1.0, dot)))
        scale = sin(angle)
        result = tuple(
            (sin((1 - fraction) * angle) * a + sin(fraction * angle) * b) / scale
            for a, b in zip(left, right, strict=True)
        )
    w, x, y, z = result
    matrix = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ]
    euler = matrix_to_euler_xyz(matrix)
    return euler[0], euler[1], euler[2]


def _distance(first: tuple[float, ...], second: tuple[float, ...]) -> float:
    return sqrt(sum((second[i] - first[i]) ** 2 for i in range(3)))


def _interpolate_pose(
    first: tuple[float, ...] | list[float],
    second: tuple[float, ...] | list[float],
    fraction: float,
) -> list[float]:
    return [first[i] + (second[i] - first[i]) * fraction for i in range(3)] + list(
        _interpolate_rotation(first, second, fraction)
    )


def validate_rack_dimensions(rows: int, columns: int) -> None:
    """Validate configured capacity without requiring taught poses."""
    for count in (rows, columns):
        if type(count) is not int or count < 2 or count > 100:
            raise ValueError("四角试管架的行列数必须是 2~100 的整数")


@dataclass(frozen=True)
class FourCornerRackGeometry:
    """A rack calibrated from four real corner holes.

    The four poses are ordered as ``A1, A-last, last-row-1, last-row-last``.
    Every intermediate target is bilinearly interpolated from those measured
    poses. Row/column pitch is only a display statistic, never an input.
    """

    arm: str
    rows: int
    columns: int
    corners: tuple[tuple[float, ...], ...]
    clearance_mm: float
    pick_extra_lift_mm: float = 0.0

    def __post_init__(self) -> None:
        if self.arm not in {"left", "right"}:
            raise ValueError("试管架必须指定 left 或 right 臂")
        validate_rack_dimensions(self.rows, self.columns)
        if len(self.corners) != 4 or any(len(pose) != 6 for pose in self.corners):
            raise ValueError("四角试管架必须提供四个六维位姿")
        if not isfinite(self.clearance_mm) or self.clearance_mm <= 0:
            raise ValueError("接近高度必须是正的有限数值")
        if (
            type(self.pick_extra_lift_mm) not in (int, float)
            or not isfinite(self.pick_extra_lift_mm)
            or self.pick_extra_lift_mm < 0
        ):
            raise ValueError("取管额外抬升高度 pick_extra_lift_mm 必须是非负的有限数值")
        if any(
            type(value) not in (int, float) or not isfinite(value)
            for pose in self.corners
            for value in pose
        ):
            raise ValueError("四角示教位姿必须是六个有限数值")
        p = self.corners
        order = (0, 1, 3, 2)
        signs: list[float] = []
        for offset in range(4):
            a = p[order[offset]]
            b = p[order[(offset + 1) % 4]]
            c = p[order[(offset + 2) % 4]]
            cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
            if abs(cross) < 1e-12:
                raise ValueError("四角示教点在 XY 平面退化或重合，请重新示教")
            signs.append(cross)
        if any(value * signs[0] <= 0 for value in signs[1:]):
            raise ValueError("四角示教点在 XY 平面交叉，请核对四个孔号顺序")

    @property
    def slot_count(self) -> int:
        return self.rows * self.columns

    @property
    def origin(self) -> tuple[float, ...]:
        return self.corners[0]

    @property
    def row_pitch_mm(self) -> float:
        return 1000 * _distance(self.corners[0], self.corners[2]) / (self.rows - 1)

    @property
    def column_pitch_mm(self) -> float:
        return 1000 * _distance(self.corners[0], self.corners[1]) / (self.columns - 1)

    @property
    def frame_id(self) -> str:
        return "device"

    def pose(self, index: int, *, above: bool) -> list[float]:
        if not 0 <= index < self.rows * self.columns:
            raise ValueError("孔位超出试管架范围")
        row, column = divmod(index, self.columns)
        u = column / (self.columns - 1)
        v = row / (self.rows - 1)
        front = _interpolate_pose(self.corners[0], self.corners[1], u)
        back = _interpolate_pose(self.corners[2], self.corners[3], u)
        pose = _interpolate_pose(front, back, v)
        if above:
            pose[2] += self.clearance_mm / 1000
        return pose

    def pick_lift_pose(self, index: int) -> list[float]:
        """Raise a gripped tube beyond the normal approach point along world Z."""
        pose = self.pose(index, above=True)
        pose[2] += self.pick_extra_lift_mm / 1000
        return pose

    def index_at_visit(self, visit: int) -> int:
        """Return the row/column index for the Tianji snake order."""
        if not 0 <= visit < self.rows * self.columns:
            raise ValueError("访问序号超出试管架范围")
        row, offset = divmod(visit, self.columns)
        column = self.columns - 1 - offset if row % 2 else offset
        return row * self.columns + column
