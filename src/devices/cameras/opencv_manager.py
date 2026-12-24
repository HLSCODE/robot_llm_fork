"""OpenCV 本地摄像头管理器 — 采集与流式推送。"""

import logging
import platform
import re
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Optional, TypedDict

from ..runtime.models import DeviceInitializationError

logger = logging.getLogger(__name__)


class _ConfiguredCamera(TypedDict):
    index: int | str
    name: str
    mjpeg_resolution: tuple[int, ...]
    exposure_us: int | None
    gain: int | None


try:
    import cv2

    _CV_AVAILABLE = True
except ImportError:
    _CV_AVAILABLE = False
    logger.debug("opencv-python 未安装 — 相机流媒体不可用")


class OpenCVCameraManager:
    """Manage one or more local webcams through OpenCV."""

    def __init__(
        self,
        cameras: Sequence[Mapping[str, object]] = (),
        fps: int = 30,
        width: int = 640,
        height: int = 480,
        jpeg_quality: int = 85,
        encode_fps: int | None = None,
        backend: Optional[int] = None,
    ) -> None:
        self._cameras = [_normalize_camera(camera) for camera in cameras]
        self._fps = fps
        self._width = width
        self._height = height
        self._jpeg_quality = jpeg_quality
        self._encode_fps = max(1, encode_fps or fps)
        self._backend = backend if backend is not None else _default_backend()

        self._captures: list[tuple[int | str, str, "cv2.VideoCapture"]] = []
        self._failed_cameras: list[dict] = []
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._latest_jpegs: list[tuple[str, str, bytes]] = []

    @property
    def is_available(self) -> bool:
        return _CV_AVAILABLE

    @property
    def camera_count(self) -> int:
        return len(self._captures)

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> dict:
        """Compatibility alias that activates every configured camera."""
        return self.activate()

    def activate(self, camera_names: Sequence[str] = ()) -> dict:
        if not _CV_AVAILABLE:
            raise RuntimeError("opencv-python 未安装")

        selected_names = {name.strip() for name in camera_names if name.strip()}
        selected_cameras = [
            camera
            for camera in self._cameras
            if not selected_names
            or camera["name"] in selected_names
            or str(camera["index"]) in selected_names
            or f"webcam:{camera['index']}" in selected_names
        ]
        if selected_names and not selected_cameras:
            raise ValueError(f"unknown camera selection: {', '.join(sorted(selected_names))}")
        active_names = {name for _index, name, _capture in self._captures}
        desired_names = {camera["name"] for camera in selected_cameras}
        if self._running and active_names == desired_names:
            return {"started": len(self._captures), "failed": 0}
        if self._running or self._captures:
            self.stop()

        self._captures.clear()
        self._failed_cameras.clear()

        for cam in selected_cameras:
            index = cam["index"]
            name = cam["name"]
            capture = _open_camera(cam, self._backend)
            try:
                if not capture.isOpened():
                    raise OSError("摄像头无法打开")
                _configure_stream(capture, cam, self._width, self._height, self._fps)
                if cam["exposure_us"] is None:
                    for prop_name in ("CAP_PROP_AUTO_WB", "CAP_PROP_AUTO_EXPOSURE"):
                        prop = getattr(cv2, prop_name, None)
                        if prop is not None:
                            capture.set(prop, 1)
                ok, _ = capture.read()
                if not ok:
                    raise OSError("摄像头无法读取画面")
            except (OSError, cv2.error) as exc:
                self._failed_cameras.append(
                    {"serial": f"webcam:{index}", "name": name, "error": str(exc)}
                )
                capture.release()
                continue

            self._captures.append((index, name, capture))

        if self._captures:
            self._running = True
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()
        else:
            logger.warning("所有本地摄像头均无法启动 (%d 路失败)", len(self._failed_cameras))

        return {"started": len(self._captures), "failed": len(self._failed_cameras)}

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=3.0)
        for _, _, capture in self._captures:
            try:
                capture.release()
            except Exception:
                pass
        self._captures.clear()
        with self._lock:
            self._latest_jpegs.clear()

    def get_latest_jpeg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_jpegs[0][2] if self._latest_jpegs else None

    def get_latest_jpegs(self) -> list[tuple[str, str, bytes]]:
        with self._lock:
            return list(self._latest_jpegs)

    def get_cameras_info(self) -> list[dict]:
        online = {index for index, _, _ in self._captures}
        failed_map = {c["serial"]: c["error"] for c in self._failed_cameras}
        result = []
        for cam in self._cameras:
            serial = f"webcam:{cam['index']}"
            item = {"serial": serial, "name": cam["name"], "online": cam["index"] in online}
            if cam["index"] not in online:
                item["error"] = failed_map.get(serial, "未启动")
            result.append(item)
        return result

    def _capture_loop(self) -> None:
        interval = 1.0 / max(self._encode_fps, 1)
        while self._running:
            frames: list[tuple[str, str, bytes]] = []
            for index, name, capture in self._captures:
                ok, frame = capture.read()
                if not ok or frame is None:
                    continue
                ok, buf = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self._jpeg_quality]
                )
                if ok:
                    frames.append((f"webcam:{index}", name, bytes(buf)))
            with self._lock:
                self._latest_jpegs = frames
            threading.Event().wait(interval)


def _normalize_camera(config: Mapping[str, object]) -> _ConfiguredCamera:
    raw_index = config.get("index", 0)
    if isinstance(raw_index, bool) or not isinstance(raw_index, (int, float, str)):
        raise TypeError("camera index must be an integer or numeric string")
    index: int | str
    if isinstance(raw_index, str) and re.fullmatch(
        r"/dev/(?:video[0-9]+|v4l/by-(?:id|path)/[^/]+-video-index[0-9]+)", raw_index
    ):
        index = raw_index
    else:
        try:
            index = int(raw_index)
        except ValueError as exc:
            raise DeviceInitializationError(
                "OpenCV camera device_id must be a device index or a local V4L2 camera path"
            ) from exc
    raw_name = config.get("name", "")
    name = str(raw_name) if raw_name else f"webcam-{index}"
    resolution = config.get("mjpeg_resolution", ())
    if not isinstance(resolution, tuple):
        raise TypeError("mjpeg_resolution must be a tuple")
    exposure_us = config.get("exposure_us")
    gain = config.get("gain")
    if exposure_us is not None and not isinstance(exposure_us, int):
        raise TypeError("exposure_us must be an integer")
    if gain is not None and not isinstance(gain, int):
        raise TypeError("gain must be an integer")
    return {
        "index": index, "name": name, "mjpeg_resolution": resolution,
        "exposure_us": exposure_us, "gain": gain,
    }


def _open_camera(camera: _ConfiguredCamera, backend: int) -> "cv2.VideoCapture":
    device = camera["index"]
    if isinstance(device, str):
        # 保留 by-id 路径，USB 重新枚举后仍打开同一台相机。
        return cv2.VideoCapture(device, cv2.CAP_V4L2)
    if camera["exposure_us"] is not None or camera["gain"] is not None:
        backend = cv2.CAP_V4L2
    return cv2.VideoCapture(device, backend)


def _configure_stream(
    capture: "cv2.VideoCapture",
    camera: _ConfiguredCamera,
    width: int,
    height: int,
    fps: int,
) -> None:
    if camera["mjpeg_resolution"]:
        width, height = camera["mjpeg_resolution"]
        capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter.fourcc(*"MJPG"))
    capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    exposure_us = camera["exposure_us"]
    if exposure_us is None:
        capture.set(cv2.CAP_PROP_FPS, fps)
    else:
        # V4L2_EXPOSURE_MANUAL = 1。绝对曝光以 100 µs 为单位，长曝光时由设备决定帧率。
        if not capture.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1):
            raise OSError("摄像头无法切换到手动曝光")
        if not capture.set(cv2.CAP_PROP_EXPOSURE, exposure_us // 100):
            raise OSError(f"摄像头无法设置曝光 {exposure_us} µs")
    gain = camera["gain"]
    if gain is not None and not capture.set(cv2.CAP_PROP_GAIN, gain):
        raise OSError(f"摄像头无法设置增益 {gain}")


def probe_opencv_cameras(
    cameras: Sequence[Mapping[str, object]],
    *,
    width: int,
    height: int,
    fps: int,
    backend: int | None,
    timeout_seconds: float,
    max_attempts: int,
) -> tuple[dict[str, object], ...]:
    """Probe local cameras sequentially without encoding frames."""
    if not _CV_AVAILABLE:
        raise RuntimeError("opencv-python 未安装")
    selected_backend = backend if backend is not None else _default_backend()
    results: list[dict[str, object]] = []
    for raw_camera in cameras:
        camera = _normalize_camera(raw_camera)
        index = camera["index"]
        name = camera["name"]
        succeeded = False
        last_error = "摄像头无法打开"
        for attempt in range(max_attempts):
            capture = _open_camera(camera, selected_backend)
            try:
                read_timeout_property = getattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC", None)
                if read_timeout_property is not None:
                    capture.set(read_timeout_property, max(1, int(timeout_seconds * 1000)))
                if not capture.isOpened():
                    last_error = "未连接"
                else:
                    _configure_stream(capture, camera, width, height, fps)
                    deadline = time.monotonic() + timeout_seconds
                    while time.monotonic() < deadline:
                        ok, frame = capture.read()
                        if ok and frame is not None:
                            succeeded = True
                            break
                    if not succeeded:
                        last_error = f"{timeout_seconds:g} 秒内未获得有效帧"
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
            finally:
                capture.release()
            if succeeded:
                break
            if last_error == "未连接":
                break
            if attempt + 1 < max_attempts:
                time.sleep(0.2)
        results.append(
            {
                "serial": f"webcam:{index}",
                "name": name,
                "online": succeeded,
                "frame_received": succeeded,
                **({} if succeeded else {"error": last_error}),
            }
        )
    return tuple(results)


def _default_backend() -> int:
    if platform.system() == "Windows":
        return int(getattr(cv2, "CAP_DSHOW", 0))
    return int(getattr(cv2, "CAP_ANY", 0))
