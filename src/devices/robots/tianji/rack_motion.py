"""Offline KeepJA planning for four-corner racks. All transforms here use mm."""

from __future__ import annotations

from collections.abc import Sequence
from importlib.resources import files
from typing import Any

import numpy as np

from ....domain.holes import coordinate_at
from ....domain.pose import pose_to_matrix
from ....domain.tube_rack import (
    FourCornerRackGeometry,
    RackJointCalibration,
    RackPlan,
    RackSegment,
)

# TJ_DebugStation uses 100 Hz for the model limits, even on a 50 Hz controller.
PLAN_HZ = 100
JOINT_TOL = 0.05  # degrees
POSITION_TOL = 0.05  # mm
ANGLE_TOL = 0.05  # degrees
MAX_SIDE_MM = 1.0
MAX_ANGLE_DEG = 1.0
MIN_SPLIT_MM = 35.0


def model_limits(joint_limits_rad: Sequence[Sequence[float]]) -> np.ndarray:
    """Intersect SDK PNVA limits with the site's more restrictive joint limits."""
    # SDK 0.2 initializes its shared kinematics backend with the first arm's model.
    # Read that same file without reinitializing the native library on a live session.
    model = files("tj_robot_proj.native.backend").joinpath("ccs_m6_40.MvKDCfg")
    rows = model.read_text(encoding="utf-8-sig").splitlines()
    limits = np.array([row.split(",")[4:8] for row in rows[1:8]], dtype=float)
    site = np.rad2deg(joint_limits_rad)
    limits[:, 0] = np.maximum(limits[:, 0], site[:, 0])
    limits[:, 1] = np.minimum(limits[:, 1], site[:, 1])
    return limits


def _world(pose: Sequence[float]) -> np.ndarray:
    matrix = np.array(pose_to_matrix(pose))
    matrix[:3, 3] *= 1000
    return matrix


def _angles(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    dots = (a * b).sum(axis=(-2, -1))
    return np.degrees(np.arccos(np.clip((dots - 1) / 2, -1, 1)))


def same_pose(a: np.ndarray, b: np.ndarray) -> bool:
    return bool(
        np.linalg.norm(a[:3, 3] - b[:3, 3]) <= POSITION_TOL
        and _angles(a[:3, :3], b[:3, :3]) <= ANGLE_TOL
    )


class Line:
    """Straight translation with shortest-arc rotation, also used on feedback."""

    def __init__(self, start: np.ndarray, end: np.ndarray) -> None:
        self.start = start
        self.end = end
        self.delta = end[:3, 3] - start[:3, 3]
        self.length2 = float(self.delta @ self.delta)
        # Log of R_end R_start^T. A 180 degree turn has no unique shortest arc.
        rotation = end[:3, :3] @ start[:3, :3].T
        self.angle = float(np.arccos(np.clip((rotation.trace() - 1) / 2, -1, 1)))
        if self.angle >= np.pi - 1e-6:
            raise ValueError("试管架路径姿态翻转，无法确定旋转方向")
        self.axis = (
            (rotation - rotation.T) / (2 * np.sin(self.angle))
            if self.angle > 1e-8
            else np.zeros((3, 3))
        )
        self.axis2 = self.axis @ self.axis

    def rotations(self, fractions: np.ndarray) -> np.ndarray:
        angles = (fractions * self.angle)[:, None, None]
        return (
            np.eye(3) + np.sin(angles) * self.axis + (1 - np.cos(angles)) * self.axis2
        ) @ self.start[:3, :3]

    def midpoint(self) -> np.ndarray:
        point = (self.start + self.end) / 2
        point[:3, :3] = self.rotations(np.array([0.5]))[0]
        return point

    def deviations(self, frames: np.ndarray) -> tuple[float, float]:
        moved = frames[:, :3, 3] - self.start[:3, 3]
        if self.length2 <= POSITION_TOL**2:
            raise ValueError("试管架直线过短或仅改变姿态，无法安全校验")
        u = np.clip(moved @ self.delta / self.length2, 0, 1)
        side = np.linalg.norm(moved - u[:, None] * self.delta, axis=1)
        angles = _angles(self.rotations(u), frames[:, :3, :3])
        return float(side.max()), float(angles.max())


class RackPlanner:
    def __init__(self, kine: Any, base_transform: Sequence[Sequence[float]], limits: Any) -> None:
        self.kine = kine
        self.base = np.array(base_transform, dtype=float)
        self.base[:3, 3] *= 1000
        self.inverse = np.linalg.inv(self.base)
        self.limits = np.asarray(limits, dtype=float)
        if (
            self.limits.shape != (7, 4)
            or not np.isfinite(self.limits).all()
            or (self.limits[:, 0] >= self.limits[:, 1]).any()
            or (self.limits[:, 2:] <= 0).any()
        ):
            raise ValueError("天机关节模型限位无效")

    def _check(self, q: np.ndarray) -> None:
        if q.shape[-1:] != (7,) or not np.isfinite(q).all():
            raise ValueError("天机七轴构型无效")
        if ((q < self.limits[:, 0]) | (q > self.limits[:, 1])).any():
            raise ValueError("试管架路径超出关节限位")

    def fk(self, q: Sequence[float]) -> np.ndarray:
        self._check(np.asarray(q))
        frame = np.asarray(self.kine.fk(list(q)), dtype=float)
        if frame.shape != (4, 4) or not np.isfinite(frame).all():
            raise ValueError("试管架关节正解失败")
        return self.base @ frame

    def solve(self, target: np.ndarray, seed: Sequence[float]) -> tuple[float, ...]:
        q = self.kine.ik((self.inverse @ target).tolist(), list(seed))
        if q is None or not same_pose(self.fk(q), target):
            raise ValueError("试管架目标逆解失败或正解与目标不符")
        return tuple(q)

    def _samples(
        self,
        start: tuple[float, ...],
        end: tuple[float, ...],
        speed: int,
    ) -> tuple[np.ndarray, int]:
        acc = 500
        while True:
            rows, ptr = self.kine.plan_linear_keep_j(
                list(start),
                list(end),
                vel=speed * 5,
                acc=acc,
                freq_hz=PLAN_HZ,
            )
            try:
                if not ptr or not 6 <= len(rows) <= 60000:
                    raise ValueError("KeepJA 规划失败或返回的轨迹点数无效")
                q = np.array(rows, dtype=float)
            finally:
                if ptr:
                    self.kine.destroy_point_set(ptr)
            if q.shape != (len(rows), 7):
                raise ValueError("KeepJA 轨迹维度错误")
            self._check(q)
            if np.max(np.abs(q[[0, -1]] - [start, end])) > JOINT_TOL:
                raise ValueError("KeepJA 首末点与指定的七轴构型不符")
            # Include acceleration from rest and deceleration to rest.
            rate = np.diff(q, axis=0, prepend=[start]) * PLAN_HZ
            change = (
                np.diff(rate, axis=0, prepend=np.zeros((1, 7)), append=np.zeros((1, 7))) * PLAN_HZ
            )
            if (np.abs(rate) <= self.limits[:, 2] + 1e-6).all() and (
                np.abs(change) <= self.limits[:, 3] + 1e-6
            ).all():
                return q, acc
            if acc == 5:
                raise ValueError("KeepJA 速度或加速度超过模型限位")
            acc = max(5, acc // 2)

    def _line(
        self,
        name: str,
        start: tuple[float, ...],
        end: tuple[float, ...],
        speed: int,
        *,
        traverse: bool = False,
    ) -> list[RackSegment]:
        line = Line(self.fk(start), self.fk(end))
        if same_pose(line.start, line.end):
            if max(abs(a - b) for a, b in zip(start, end, strict=True)) > JOINT_TOL:
                raise ValueError(f"{name} 位姿重合但七轴构型不同")
            return []
        if line.length2 <= POSITION_TOL**2:
            raise ValueError(f"{name} 仅改变姿态，拒绝零长度直线")
        q, acc = self._samples(start, end, speed)
        frames = np.array([self.fk(row) for row in q])
        if not same_pose(frames[-1], line.end):
            raise ValueError(f"{name} 轨迹终点与目标位姿不符")
        side, angle = line.deviations(frames)
        if side > MAX_SIDE_MM or angle > MAX_ANGLE_DEG:
            if (
                traverse
                and abs(line.delta[2]) <= POSITION_TOL
                and np.linalg.norm(line.delta[:2]) > MIN_SPLIT_MM
            ):
                mid = self.solve(line.midpoint(), np.mean([start, end], axis=0))
                return self._line("等高横移中点", start, mid, speed, traverse=True) + self._line(
                    name,
                    mid,
                    end,
                    speed,
                    traverse=True,
                )
            raise ValueError(f"{name} 轨迹超限，侧偏 {side:.4f} mm，姿态偏差 {angle:.4f}°")
        return [
            RackSegment(name, start, end, tuple(map(tuple, q.tolist())), speed, acc, side, angle)
        ]

    def check_calibration(
        self, rack: FourCornerRackGeometry, calibration: RackJointCalibration,
    ) -> None:
        """Compare all corners in world coordinates without generating any motion."""
        last = (rack.rows - 1) * rack.columns
        indices = (0, rack.columns - 1, last, last + rack.columns - 1)
        errors = []
        for index, pose, joints in zip(
            indices, rack.corners, calibration.corner_joints_deg, strict=True
        ):
            measured = self.fk(joints)
            measured[1, 3] += calibration.world_y_offset_mm
            target = _world(pose)
            if not same_pose(measured, target):
                delta = target[:3, 3] - measured[:3, 3]
                angle = _angles(target[:3, :3], measured[:3, :3])
                errors.append(
                    f"{coordinate_at(index, rack.columns)}（第 {index + 1} 孔）"
                    f"位置差 {np.linalg.norm(delta):.3f} mm，"
                    f"ΔY {delta[1]:+.3f} mm，姿态差 {angle:.3f}°"
                )
        if errors:
            raise ValueError(
                f"试管架四角示教位姿与关节角不符，世界 Y 修正量 {calibration.world_y_offset_mm:g} mm。"
                "请核对同次示教的位姿和七轴角。\n" + "\n".join(errors)
            )

    def plan(
        self,
        rack: FourCornerRackGeometry,
        calibration: RackJointCalibration,
        index: int,
        current: Sequence[float],
        speed: int,
    ) -> RackPlan:
        if type(speed) is not int or not 1 <= speed <= 100:
            raise ValueError("速度比例必须为 1～100")
        speed = min(speed, calibration.max_velocity_percent)
        self.check_calibration(rack, calibration)
        corners = calibration.corner_joints_deg

        def targets(hole: int) -> tuple[tuple[float, ...], tuple[float, ...]]:
            row, col = divmod(hole, rack.columns)
            u, v = col / (rack.columns - 1), row / (rack.rows - 1)
            weights = [(1 - u) * (1 - v), u * (1 - v), (1 - u) * v, u * v]
            seed = np.array(weights) @ np.asarray(corners)
            bottom = self.solve(_world(rack.pose(hole, above=False)), seed)
            return bottom, self.solve(_world(rack.pose(hole, above=True)), bottom)

        lower, upper = targets(index)
        entry = calibration.entry_joints_deg
        if not entry:
            if rack.arm == "left":
                raise ValueError("左臂缺少夹取前置位")
            entry = targets(0)[1] if index else upper
        origin, reference = self.fk(current), self.fk(entry)
        highest = max(c[2] for c in rack.corners) * 1000
        if rack.arm == "left" and reference[2, 3] < highest + rack.clearance_mm - POSITION_TOL:
            raise ValueError("左臂夹取前置位低于整架最高上方位")
        if origin[2, 3] <= highest + POSITION_TOL:
            raise ValueError("起点处于试管架低位，无法确认可横移")

        approach: list[RackSegment] = []
        q = tuple(current)

        def add(name: str, target: tuple[float, ...], *, traverse: bool = False) -> None:
            nonlocal q
            segments = self._line(name, q, target, speed, traverse=traverse)
            approach.extend(segments)
            if segments:
                q = segments[-1].end_deg

        # Reach the rack entry at the higher of the two Z values.
        if not same_pose(origin, reference):
            dz = reference[2, 3] - origin[2, 3]
            if abs(dz) > POSITION_TOL:
                high = (origin if dz > 0 else reference).copy()
                high[2, 3] += abs(dz)
                if not same_pose(high, reference if dz > 0 else origin):
                    add("前置位接近", self.solve(high, q if dz > 0 else entry), traverse=dz < 0)
        add("试管架前置位", entry, traverse=True)
        above = self.fk(upper)
        # The project can select any hole directly on either rack. Use the
        # same high traverse for non-adjacent right-hand holes as for the left.
        if above[2, 3] - reference[2, 3] > POSITION_TOL:
            high = reference.copy()
            high[2, 3] = above[2, 3]
            add("前置位竖直上提", self.solve(high, entry))
        elif reference[2, 3] - above[2, 3] > POSITION_TOL:
            above[2, 3] = reference[2, 3]
            if not same_pose(above, reference):
                add("前置位高度对准", self.solve(above, upper), traverse=True)
        add("到孔上方", upper, traverse=True)
        (down,) = self._line("下探", q, lower, speed)
        (lift,) = self._line("抬升", lower, upper, speed)
        return RackPlan(tuple(approach), down, lift)
