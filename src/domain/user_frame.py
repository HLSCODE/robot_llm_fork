"""Three measured origins in metres define a right-handed user frame."""

from math import dist, isfinite
from collections.abc import Sequence


def point_in_user_frame(
    point: Sequence[float], frame: Sequence[Sequence[float]],
) -> tuple[float, ...]:
    """Project a device-frame position onto the calibrated axes, relative to their origin."""
    delta = [point[i] - frame[i][3] for i in range(3)]
    return tuple(sum(delta[i] * frame[i][axis] for i in range(3)) for axis in range(3))


def frame_matrix(points: Sequence[Sequence[float]]) -> list[list[float]]:
    if len(points) != 3 or any(len(p) != 3 or not all(isfinite(v) for v in p) for p in points):
        raise ValueError("标定需要三个有限的三维坐标")
    origin, xp, yp = points

    def direction(p: Sequence[float]) -> list[float]:
        length = dist(p, origin)
        if length < 0.001:
            raise ValueError("方向点与原点至少相隔 1 mm")
        return [(a - b) / length for a, b in zip(p, origin, strict=True)]

    def cross(a: Sequence[float], b: Sequence[float]) -> list[float]:
        return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]

    x = direction(xp)
    normal = cross(x, direction(yp))
    length = dist(normal, (0, 0, 0))
    if length < 0.05:
        raise ValueError("三个点接近共线，请重采 XY 平面点")
    z = [v / length for v in normal]
    y = cross(z, x)
    return [[x[i], y[i], z[i], float(origin[i])] for i in range(3)] + [[0.0, 0.0, 0.0, 1.0]]
