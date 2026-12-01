"""Cartesian pose transforms in metres and radians (Rz @ Ry @ Rx)."""

import math
from collections.abc import Iterable


def pose_to_matrix(pose: Iterable[float]) -> list[list[float]]:
    x, y, z, rx, ry, rz = [float(v) for v in pose]
    r = euler_xyz_to_matrix(rx, ry, rz)
    return [
        [r[0][0], r[0][1], r[0][2], x],
        [r[1][0], r[1][1], r[1][2], y],
        [r[2][0], r[2][1], r[2][2], z],
        [0.0, 0.0, 0.0, 1.0],
    ]


def matrix_to_pose(matrix: list[list[float]]) -> list[float]:
    rot = [row[:3] for row in matrix[:3]]
    rx, ry, rz = matrix_to_euler_xyz(rot)
    pose = [matrix[0][3], matrix[1][3], matrix[2][3], rx, ry, rz]
    return [round(v, 6) for v in pose]


def euler_xyz_to_matrix(rx: float, ry: float, rz: float) -> list[list[float]]:
    """Convert RealMan pose Euler angles to a rotation matrix.

    The rest of the project uses scipy/vision convention R = Rz @ Ry @ Rx.
    """
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)

    return [
        [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
        [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
        [-sy, cy * sx, cy * cx],
    ]


def matrix_to_euler_xyz(rot: list[list[float]]) -> list[float]:
    sy = max(-1.0, min(1.0, -rot[2][0]))
    ry = math.asin(sy)
    cy = math.cos(ry)

    if abs(cy) > 1e-9:
        rx = math.atan2(rot[2][1], rot[2][2])
        rz = math.atan2(rot[1][0], rot[0][0])
    else:
        rx = 0.0
        rz = math.atan2(-rot[0][1], rot[1][1])

    return [rx, ry, rz]


def matmul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    rows = len(a)
    cols = len(b[0])
    inner = len(b)
    return [
        [sum(a[i][k] * b[k][j] for k in range(inner)) for j in range(cols)]
        for i in range(rows)
    ]
