"""OpenCV camera provider."""

from __future__ import annotations

from ....configuration.settings import VisionSettings
from ...runtime.models import DeviceCapability, DeviceInitializationError
from ..opencv_manager import OpenCVCameraManager, probe_opencv_cameras
from ..provider import CameraProviderDefinition


def _cameras(settings: VisionSettings) -> list[dict[str, object]]:
    profiles = settings.camera_profiles_for_provider("opencv")
    if not profiles:
        raise DeviceInitializationError(
            "OpenCV provider requires at least one [[vision.cameras]] profile"
        )
    return [
        {
            "index": profile.device_id.strip(),
            "name": profile.name,
            "mjpeg_resolution": profile.mjpeg_resolution,
            "exposure_us": profile.exposure_us,
            "gain": profile.gain,
        }
        for profile in profiles
    ]


def create_opencv_camera(settings: VisionSettings) -> OpenCVCameraManager:
    return OpenCVCameraManager(
        cameras=_cameras(settings),
        fps=settings.webcam_fps,
        width=settings.webcam_width,
        height=settings.webcam_height,
        jpeg_quality=settings.webcam_jpeg_quality,
        encode_fps=settings.camera_encode_fps,
    )


def probe_opencv_provider(
    settings: VisionSettings,
    timeout_seconds: float,
    max_attempts: int,
) -> tuple[dict[str, object], ...]:
    return probe_opencv_cameras(
        _cameras(settings),
        width=settings.webcam_width,
        height=settings.webcam_height,
        fps=settings.webcam_fps,
        backend=None,
        timeout_seconds=timeout_seconds,
        max_attempts=max_attempts,
    )


OPENCV_CAMERA_PROVIDER = CameraProviderDefinition(
    name="opencv",
    capabilities=frozenset({DeviceCapability.CAMERA}),
    create=create_opencv_camera,
    probe=probe_opencv_provider,
)

__all__ = ["OPENCV_CAMERA_PROVIDER", "create_opencv_camera"]
