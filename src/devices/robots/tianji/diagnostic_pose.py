"""Read-only MoveL estimates from cached feedback, independent of native FK."""

from collections.abc import Sequence
from functools import cache
from importlib.resources import files
from math import cos, degrees, radians, sin
from typing import Any


@cache
def _model() -> tuple[tuple[float, ...], ...]:
    # SDK 0.2 initializes both arms from the first modified DH table.
    model = files("tj_robot_proj.native.backend").joinpath("ccs_m6_40.MvKDCfg")
    rows = model.read_text(encoding="utf-8-sig").splitlines()[1:9]
    return tuple(tuple(map(float, row.split(",")[:4])) for row in rows)


def describe_pose(
    base: Sequence[Sequence[float]], joints: Sequence[float], target: Any, tolerance: float,
) -> tuple[str, bool]:
    """Estimate the world end pose and SDK tolerance result for logging only."""
    import numpy as np
    from tj_robot_proj import SE3

    if len(joints) != 7 or not np.isfinite(joints).all():
        raise ValueError("天机七轴反馈无效")
    # The eighth row is the fixed flange. MoveL targets the end frame, before the tool.
    frame = np.eye(4)
    for (alpha, a, d, offset), q in zip(_model(), (*joints, 0.0), strict=True):
        angle, theta = radians(alpha), radians(offset + q)
        ca, sa, ct, st = cos(angle), sin(angle), cos(theta), sin(theta)
        frame = frame @ [
            [ct, -st, 0, a],
            [ca * st, ca * ct, -sa, -d * sa],
            [sa * st, sa * ct, ca, d * ca],
            [0, 0, 0, 1],
        ]
    frame[:3, 3] *= 0.001
    actual = SE3.from_matrix(base) @ SE3.from_matrix(frame, normalize=True)
    relative = actual.inverse() @ target
    error = relative.log()
    pose = tuple(round(float(v), 6) for v in (*actual.translation, *actual.rotation.xyz_euler))
    text = (
        f"估算末端位姿（m/rad） {pose}，距终点 {np.linalg.norm(relative.translation) * 1000:.4f} mm，"
        f"姿态误差 {degrees(np.linalg.norm(error[:3])):.4f}°"
    )
    return text, bool(np.all(np.abs(error) < tolerance))
