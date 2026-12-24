"""Inspect one camera frame against the configured liquid-level calibration."""

from __future__ import annotations

from functools import lru_cache
import json
import math
from pathlib import Path
from threading import Lock
from typing import cast

import cv2
import numpy as np
from numpy.typing import NDArray

from ...configuration.runtime_paths import application_root
from ...configuration.settings import VisionSettings
from ...devices import CameraSource
from ..frames import capture_color_frame
from ..models import VisionPipelineResult
from . import refill_decision
from .labels import save_detection, save_frame
from .meter import Sam3Segmenter, detect

_inference_lock = Lock()


@lru_cache(maxsize=1)
def _load_segmenter(weights: Path) -> Sam3Segmenter:
    return Sam3Segmenter(weights)


def _read_baseline(path: Path) -> tuple[float, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or data.get("method") != "surface_band"
    ):
        raise ValueError("液面基准文件格式或检测方式不正确，请重新标定")
    for key in ("height_px", "diameter_px"):
        value = data.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"液面基准 {key} 不正确，请重新标定")
    return float(data["height_px"]), float(data["diameter_px"])


def inspect_frame(
    frame: NDArray[np.uint8],
    *,
    upright: bool = False,
    settings: VisionSettings = VisionSettings(),
    debug_directory: Path | None = None,
) -> VisionPipelineResult:
    if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3 or not frame.size:
        raise ValueError("液面检测需要非空的 BGR 彩色图像")
    if debug_directory is not None:
        save_frame(debug_directory, frame)
    if min(frame.shape[:2]) < 32:
        raise ValueError("液面检测需要至少 32×32 的 BGR 彩色图像")

    assets = application_root() / settings.meniscus_assets_dir
    height, diameter = _read_baseline(assets / "data" / "threshold.json")
    image = (
        frame
        if upright
        else cast(NDArray[np.uint8], cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE))
    )
    # Serialize both cold loads and inference to avoid duplicating the multi-GB model.
    with _inference_lock:
        level, reason, count = detect(image, _load_segmenter(assets / "weights"))

    threshold = None
    refill = None
    decision = None
    if level is not None:
        threshold = height * level.diameter / diameter
        refill, decision = refill_decision(level.height, threshold)
        if debug_directory is not None:
            save_detection(debug_directory, image, level, threshold, decision, upright)

    return VisionPipelineResult(
        successful=True,
        frames_processed=1,
        inference_count=count,
        outputs={
            "detected": level is not None,
            "reason": reason,
            "height_px": level.height if level else None,
            "diameter_px": level.diameter if level else None,
            "surface_y": level.surface if level else None,
            "tip_y": level.tip if level else None,
            "method": "surface_band",
            "prompt": level.liquid.prompt if level else None,
            "score": level.liquid.score if level else None,
            "tube_score": level.tube.score if level else None,
            "reference_height_px": height,
            "threshold_px": threshold,
            "refill": refill,
            "result": decision,
        },
    )


def measure_meniscus(
    camera: CameraSource,
    name: str,
    upright: bool,
    settings: VisionSettings,
    debug_directory: str,
) -> VisionPipelineResult:
    return inspect_frame(
        capture_color_frame(camera, name),
        upright=upright,
        settings=settings,
        debug_directory=Path(debug_directory),
    )
