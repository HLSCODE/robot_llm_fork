from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from src.configuration.settings import CameraProfile, VisionSettings
from src.devices.cameras.registry import (
    CAMERA_PROVIDERS,
    resolve_camera_provider,
)
from src.devices.cameras.providers.opencv import create_opencv_camera, probe_opencv_provider
from src.devices.cameras.providers.realsense import create_realsense_camera
from src.devices.displays.registry import (
    EXPRESSION_DISPLAY_PROVIDERS,
    resolve_expression_display_provider,
)
from src.devices.motion.mobile_base.tcp.adapter import TcpMobileBaseAdapter
from src.devices.runtime.models import DeviceCapability, DeviceInitializationError


class CameraProviderTests(unittest.TestCase):
    def test_built_in_providers_share_camera_capability(self) -> None:
        self.assertEqual({"opencv", "realsense"}, set(CAMERA_PROVIDERS))
        for provider in CAMERA_PROVIDERS.values():
            self.assertIn(DeviceCapability.CAMERA, provider.capabilities)

    def test_unknown_provider_fails_instead_of_falling_back(self) -> None:
        with self.assertRaisesRegex(
            DeviceInitializationError,
            "unsupported camera provider: unknown",
        ):
            resolve_camera_provider(
                VisionSettings(
                    cameras=(
                        CameraProfile(
                            name="fixture",
                            provider="unknown",
                            device_id="fixture-device",
                        ),
                    )
                )
            )

    def test_empty_camera_catalog_does_not_imply_realsense(self) -> None:
        with self.assertRaisesRegex(
            DeviceInitializationError,
            "camera catalog must contain at least one profile",
        ):
            resolve_camera_provider(VisionSettings())

    def test_opencv_provider_is_created_idle(self) -> None:
        manager = MagicMock()
        settings = VisionSettings(cameras=(CameraProfile("fixture", "opencv", "0"),))

        with patch(
            "src.devices.cameras.providers.opencv.OpenCVCameraManager",
            return_value=manager,
        ):
            created = create_opencv_camera(settings)

        self.assertIs(manager, created)
        manager.start.assert_not_called()

    def test_opencv_probe_and_capture_use_the_selected_cameras_mjpeg_resolution(self) -> None:
        import cv2
        import numpy as np

        settings = VisionSettings(cameras=(
            CameraProfile("left", "opencv", "0"),
            CameraProfile("right", "opencv", "2", mjpeg_resolution=(1920, 1200)),
        ))
        streams = []

        def open_camera(index, backend):
            properties = {}
            streams.append((index, properties))
            camera = MagicMock()
            camera.set.side_effect = properties.__setitem__
            camera.read.return_value = (True, np.zeros((16, 16, 3), np.uint8))
            return camera

        with patch("cv2.VideoCapture", side_effect=open_camera):
            probe_opencv_provider(settings, 0.5, 1)
            manager = create_opencv_camera(settings)
            try:
                self.assertEqual(1, manager.activate(("right",))["started"])
            finally:
                manager.stop()

        self.assertEqual([0, 2, 2], [index for index, _ in streams])
        left = streams[0][1]
        self.assertEqual((640, 480), (left[cv2.CAP_PROP_FRAME_WIDTH], left[cv2.CAP_PROP_FRAME_HEIGHT]))
        self.assertNotIn(cv2.CAP_PROP_FOURCC, left)
        for _, right in streams[1:]:
            self.assertEqual(cv2.VideoWriter_fourcc(*"MJPG"), right[cv2.CAP_PROP_FOURCC])
            self.assertEqual(1920, right[cv2.CAP_PROP_FRAME_WIDTH])
            self.assertEqual(1200, right[cv2.CAP_PROP_FRAME_HEIGHT])

    def test_invalid_camera_resolution_is_rejected_before_opening_a_device(self) -> None:
        for resolution in ((1920,), (1920, 0)):
            with self.assertRaisesRegex(ValueError, "mjpeg_resolution"):
                CameraProfile("right", "opencv", "2", mjpeg_resolution=resolution)

    def test_uvc_probe_and_activation_use_the_same_device_and_manual_controls(self) -> None:
        import cv2
        import numpy as np

        path = "/dev/v4l/by-id/usb-Global_Shutter_Camera_1234-video-index0"
        settings = VisionSettings(cameras=(
            CameraProfile("left", "opencv", "0"),
            CameraProfile(
                "right", "opencv", path, mjpeg_resolution=(1920, 1200),
                exposure_us=156000, gain=128,
            ),
        ))
        streams = []

        def open_camera(device, backend):
            capture = MagicMock()
            capture.read.return_value = (True, np.zeros((1200, 1920, 3), np.uint8))
            streams.append((device, backend, capture))
            return capture

        with patch("cv2.VideoCapture", side_effect=open_camera):
            results = probe_opencv_provider(settings, 0.5, 1)
            self.assertTrue(all(result["online"] for result in results))
            manager = create_opencv_camera(settings)
            try:
                self.assertEqual({"started": 1, "failed": 0}, manager.activate(("right",)))
            finally:
                manager.stop()

        self.assertEqual([0, path, path], [device for device, _, _ in streams])
        controls = {cv2.CAP_PROP_AUTO_EXPOSURE, cv2.CAP_PROP_EXPOSURE, cv2.CAP_PROP_GAIN}
        self.assertFalse(any(c.args[0] in controls for c in streams[0][2].set.call_args_list))
        for _, backend, capture in streams[1:]:
            self.assertEqual(cv2.CAP_V4L2, backend)
            self.assertEqual(
                [(cv2.CAP_PROP_AUTO_EXPOSURE, 1), (cv2.CAP_PROP_EXPOSURE, 1560),
                 (cv2.CAP_PROP_GAIN, 128)],
                [c.args for c in capture.set.call_args_list if c.args[0] in controls],
            )
            capture.set.assert_any_call(cv2.CAP_PROP_FRAME_WIDTH, 1920)
            capture.set.assert_any_call(cv2.CAP_PROP_FRAME_HEIGHT, 1200)

    def test_uvc_control_failure_is_reported_and_handle_released(self) -> None:
        import cv2

        settings = VisionSettings(cameras=(
            CameraProfile("right", "opencv", "/dev/video2", gain=0),
        ))
        capture = MagicMock()
        capture.set.side_effect = lambda prop, value: prop != cv2.CAP_PROP_GAIN
        with patch("cv2.VideoCapture", return_value=capture):
            result, = probe_opencv_provider(settings, 0.5, 1)
            self.assertFalse(result["online"])
            self.assertIn("增益", result["error"])
            manager = create_opencv_camera(settings)
            self.assertEqual({"started": 0, "failed": 1}, manager.activate())
            self.assertIn("增益", manager.get_cameras_info()[0]["error"])
        self.assertEqual(2, capture.release.call_count)
        capture.read.assert_not_called()

    def test_opencv_rejects_non_camera_sources_and_invalid_uvc_settings(self) -> None:
        for device in ("movie.mp4", "https://example.org/stream", "/dev/v4l/by-id/../file"):
            with self.subTest(device=device), self.assertRaises(DeviceInitializationError):
                create_opencv_camera(VisionSettings(cameras=(CameraProfile("a", "opencv", device),)))
        with self.assertRaisesRegex(ValueError, "exposure_us"):
            CameraProfile("a", "opencv", "/dev/video2", exposure_us=0)
        with self.assertRaisesRegex(ValueError, "gain"):
            CameraProfile("a", "opencv", "/dev/video2", gain=-1)
        with self.assertRaisesRegex(ValueError, "OpenCV"):
            CameraProfile("a", "realsense", "12345", exposure_us=10000)

    def test_realsense_provider_is_created_idle(self) -> None:
        manager = MagicMock()
        settings = VisionSettings(cameras=(CameraProfile("fixture", "realsense", "serial"),))

        with patch(
            "src.devices.cameras.providers.realsense.RealSenseManager",
            return_value=manager,
        ):
            created = create_realsense_camera(settings)

        self.assertIs(manager, created)
        manager.start.assert_not_called()


class DisplayProviderTests(unittest.TestCase):
    def test_t5l_provider_is_registered_explicitly(self) -> None:
        provider = resolve_expression_display_provider("t5l_dgusii")
        self.assertIs(provider, EXPRESSION_DISPLAY_PROVIDERS["t5l_dgusii"])

    def test_unknown_provider_fails_without_dynamic_import(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported expression display"):
            resolve_expression_display_provider("missing")


class _FakeMobileBaseClient:
    def __init__(self, responses: list[dict[str, object]]) -> None:
        self.connected = False
        self.responses = list(responses)
        self.commands: list[dict[str, object]] = []
        self.closed = False

    def connect(self) -> None:
        self.connected = True

    def send_command(self, command) -> None:
        self.commands.append(dict(command))

    def receive_response(self) -> dict[str, object]:
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


class TcpMobileBaseAdapterTests(unittest.TestCase):
    def test_adapter_translates_move_and_ignores_status_updates(self) -> None:
        client = _FakeMobileBaseClient(
            [
                {"cmd": 1, "execute": 0.3},
                {"cmd": 1, "result": True},
            ]
        )
        adapter = TcpMobileBaseAdapter(client)

        self.assertTrue(adapter.move_to_position(4, 2))
        self.assertEqual([{"cmd": 1, "id": 4, "cid": 2}], client.commands)
        self.assertTrue(adapter.get_last_result())

    def test_adapter_rejects_a_mismatched_response(self) -> None:
        client = _FakeMobileBaseClient([{"cmd": 1, "result": True}])
        adapter = TcpMobileBaseAdapter(client)

        with self.assertRaisesRegex(ValueError, "does not match"):
            adapter.move_slowly(1.0, 2.0, 3.0)


if __name__ == "__main__":
    unittest.main()
