"""Store the camera frame and any detection artifacts in the current vision run."""

from pathlib import Path

import cv2
import numpy as np
from numpy.typing import NDArray

from ...persistence.json_documents import write_json_atomic
from .meter import Level


def _save_png(path: Path, image: NDArray[np.uint8]) -> None:
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise OSError(f"无法编码液面检测图像 {path.name}")
    path.write_bytes(encoded.tobytes())


def save_frame(directory: Path, frame: NDArray[np.uint8]) -> None:
    _save_png(directory / "frame.png", frame)


def _comparison(image: NDArray[np.uint8], level: Level, threshold: float) -> NDArray[np.uint8]:
    marked = image.copy()
    mask = level.liquid.mask
    marked[mask] = 0.65 * marked[mask] + 0.35 * np.array([245, 140, 35])
    tube = level.tube.mask.astype(np.uint8)
    contours, _ = cv2.findContours(tube, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(marked, contours, -1, (80, 210, 60), 2)
    x, y, w, h = cv2.boundingRect(tube)
    surface, ref = round(level.surface), round(level.tip - threshold)
    cv2.line(marked, (x - 25, ref), (x + w + 25, ref), (0, 170, 255), 3)
    cv2.line(marked, (x, surface), (x + w, surface), (30, 30, 245), 2)
    roi = np.s_[max(0, y - 25) : y + h + 25, max(0, x - 34) : x + w + 34]
    return np.hstack((image[roi], marked[roi]))


def save_detection(
    directory: Path,
    image: NDArray[np.uint8],
    level: Level,
    threshold: float,
    decision: str,
    upright: bool,
) -> None:
    mask = level.liquid.mask.astype(np.uint8) * 255
    if not upright:
        mask = cv2.rotate(mask, cv2.ROTATE_90_CLOCKWISE)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    shapes = [
        {
            "label": "liquid_surface",
            "points": contour[:, 0].tolist(),
            "shape_type": "polygon",
            "group_id": None,
            "flags": {},
        }
        for contour in contours
        if cv2.contourArea(contour) > 0
    ]
    _save_png(directory / "frame_mask.png", mask)
    _save_png(directory / "comparison.png", _comparison(image, level, threshold))
    write_json_atomic(
        directory / "frame.json",
        {
            "version": "5.0.0",
            "flags": {},
            "shapes": shapes,
            "imageData": None,
            "imagePath": "frame.png",
            "imageHeight": mask.shape[0],
            "imageWidth": mask.shape[1],
            "maskPath": "frame_mask.png",
            "rotationToUpright": 0 if upright else 90,
            "height_px": level.height,
            "threshold_px": threshold,
            "result": decision,
            "surface_axis": "y" if upright else "x",
            "surface_px": level.surface if upright else mask.shape[1] - 1 - level.surface,
        },
    )
