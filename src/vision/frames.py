"""Bounded color frame acquisition shared by read-only and motion-based vision."""

import time

import cv2
import numpy as np
from numpy.typing import NDArray

from ..devices import CameraSource, DepthCameraSource


def _decode_jpeg(jpeg_bytes: bytes) -> NDArray[np.uint8] | None:
    data = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def capture_color_frame(
    camera: CameraSource,
    camera_name: str | None = None,
    timeout_seconds: float = 10.0,
) -> NDArray[np.uint8]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if isinstance(camera, DepthCameraSource):
            depth_frame = camera.get_latest_depth_frame(camera_name)
            if depth_frame is not None:
                return depth_frame.color_bgr
        jpegs = camera.get_latest_jpegs()
        for serial, name, jpeg in jpegs:
            if camera_name and camera_name not in {serial, name}:
                continue
            frame = _decode_jpeg(jpeg)
            if frame is not None:
                return frame
        if jpegs and not camera_name:
            frame = _decode_jpeg(jpegs[0][2])
            if frame is not None:
                return frame
        time.sleep(0.2)

    raise RuntimeError(f"相机取帧超时: {camera_name or '(auto)'}")
