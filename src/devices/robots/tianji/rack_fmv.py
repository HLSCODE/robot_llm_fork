"""Convert verified KeepJA joint samples to per-arm Tianji PVT files."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import tempfile

import numpy as np

PLAYBACK_HZ = 50
FMV_HZ = 500
_STEPS = FMV_HZ // PLAYBACK_HZ
_ROW = "Z %.6f$A %.6f$B %.6f$C %.6f$U %.6f$V %.6f$W %.6f$X 0.000000$Y 0.000000$"


def _validate(points: np.ndarray) -> None:
    if points.ndim != 2 or points.shape[1] != 7 or len(points) < 2 or not np.isfinite(points).all():
        raise ValueError("试管架 FMV 轨迹须包含至少两帧有限的七轴关节角")


def resample_fmv(points_deg: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray:
    """Return the exact 500 Hz angles to preflight, including both endpoints."""
    q = np.asarray(points_deg, dtype=float)
    _validate(q)
    # Velocities are in degrees per original interval. Start and end at rest.
    # A limited central difference also stops at reversals and repeated points.
    delta = np.diff(q, axis=0)
    left, right = delta[:-1], delta[1:]
    velocity = np.zeros_like(q)
    limit = 2 * np.minimum(abs(left), abs(right))
    velocity[1:-1] = np.where(
        np.sign(left) == np.sign(right),
        np.clip((left + right) / 2, -limit, limit),
        0,
    )

    # Linear velocity on each half interval. Its integral is exactly delta.
    # The slope limit keeps the midpoint velocity in the direction of travel.
    mid = 2 * delta - (velocity[:-1] + velocity[1:]) / 2
    dense = np.empty((len(delta) * _STEPS + 1, 7))
    dense[::_STEPS] = q
    for i in range(1, _STEPS):
        t = min(i, _STEPS - i) / _STEPS
        if i <= _STEPS // 2:
            dense[i::_STEPS] = q[:-1] + t * ((1 - t) * velocity[:-1] + t * mid)
        else:
            dense[i::_STEPS] = q[1:] - t * ((1 - t) * velocity[1:] + t * mid)
    return dense.round(6, out=dense)


def write_fmv(cache_dir: Path, arm: str, points_deg: np.ndarray) -> Path:
    """Publish one preflighted segment while the caller holds the arm lock."""
    if arm not in ("A", "B"):
        raise ValueError("试管架 FMV 机械臂必须为 A 或 B")
    q = np.asarray(points_deg, dtype=float)
    _validate(q)
    if not np.array_equal(q, np.round(q, 6)):
        raise ValueError("试管架 FMV 必须按文件精度预检后写入")
    target = cache_dir / ("left.fmv" if arm == "A" else "right.fmv")
    if cache_dir.is_symlink() or cache_dir.is_junction() or target.is_symlink():
        raise ValueError("试管架 FMV 缓存目录和文件不能是符号链接")
    cache_dir.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(
        mode="w",
        dir=cache_dir,
        encoding="ascii",
        newline="\n",
        delete=False,
    )
    temporary = Path(stream.name)
    try:
        with stream:
            np.savetxt(stream, q, fmt=_ROW, header=f"PoinType=9@{len(q)}", comments="")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
