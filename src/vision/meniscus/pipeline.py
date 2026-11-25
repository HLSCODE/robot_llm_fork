"""Single-frame, local OpenCV inspection of an upright, backlit 1.5 mL EP tube."""

import numpy as np

from ...devices import CameraSource
from ..frames import capture_color_frame
from ..models import VisionPipelineResult
from .level import detect_meniscus
from .tube import detect_tube_opencv


def _not_detected(
    reason: str, threshold: float, bbox: list[int] | None = None
) -> VisionPipelineResult:
    # A valid observation with no reliable measurement is not a camera failure or 0 mL.
    return VisionPipelineResult(
        True,
        1,
        1,
        {
            "detected": False,
            "reason": reason,
            "bbox": bbox,
            "meniscus_y": None,
            "tube_top": None,
            "tube_bottom": None,
            "liquid_height_px": None,
            "fill_percent": None,
            "volume_ml": None,
            "confidence": None,
            "min_fill_percent": threshold,
            "allow_grasp": False,
        },
    )


def inspect_frame(frame: np.ndarray, min_fill_percent: float = 10) -> VisionPipelineResult:
    if not 0 <= min_fill_percent <= 100:
        raise ValueError("液量判断阈值必须在 0 到 100 之间")
    if (
        frame.dtype != np.uint8
        or frame.ndim != 3
        or frame.shape[2] != 3
        or min(frame.shape[:2]) < 32
    ):
        raise ValueError("液面检测需要至少 32×32 的 BGR 彩色图像")
    h, w = frame.shape[:2]
    # The upstream snapshot pipeline uses a centred 62% × 88% ROI.
    rw, rh = max(32, int(w * 0.62)), max(32, int(h * 0.88))
    x, y = (w - rw) // 2, (h - rh) // 2
    roi = frame[y : y + rh, x : x + rw]
    box = detect_tube_opencv(roi, padding=0.10, padding_bottom=0.22)
    if box is None:
        return _not_detected("tube_not_found", min_fill_percent)
    x1, y1, x2, y2 = box
    bbox = [x + x1, y + y1, x + x2, y + y2]
    level = detect_meniscus(
        roi[y1:y2, x1:x2],
        tube_top_frac=0.18,
        tube_bottom_frac=0.05,
        center_x_left=0.28,
        center_x_right=0.72,
        meniscus_min_peak=0.30,
        empty_peak_max=0.26,
    )
    if level.meniscus_y is None:
        return _not_detected("meniscus_not_found", min_fill_percent, bbox)
    fill = int(level.fill_percent)
    confidence = 0.55 + level.peak_score * 0.45 if level.fill_percent > 1 else 1 - level.peak_score
    return VisionPipelineResult(
        True,
        1,
        1,
        {
            "detected": True,
            "reason": None,
            "bbox": bbox,
            "meniscus_y": int(level.meniscus_y),
            "tube_top": int(level.tube_top),
            "tube_bottom": int(level.tube_bottom),
            "liquid_height_px": int(level.tube_bottom - level.meniscus_y),
            "fill_percent": fill,
            "volume_ml": round(fill * 1.5 / 100, 3),
            "confidence": round(max(0.0, min(1.0, confidence)), 4),
            "min_fill_percent": min_fill_percent,
            "allow_grasp": bool(level.fill_percent >= min_fill_percent),
        },
    )


def measure_meniscus(
    camera: CameraSource, name: str, min_fill_percent: float
) -> VisionPipelineResult:
    return inspect_frame(capture_color_frame(camera, name), min_fill_percent)
