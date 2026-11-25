"""Exercise the local OpenCV path without the reference checkout or a live camera."""

from importlib import import_module

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

pipeline = import_module("src.vision.meniscus.pipeline")


def tube_image():
    frame = np.full((480, 640, 3), 245, np.uint8)
    tube = np.array([(280, 55), (360, 55), (360, 320), (320, 425), (280, 320)])
    cv2.polylines(frame, [tube], True, (115, 115, 115), 3)
    liquid = np.array([(283, 225), (357, 225), (357, 319), (320, 417), (283, 319)])
    cv2.fillPoly(frame, [liquid], (155, 135, 235))
    return frame


def test_measure_selected_camera_and_export_observed_level():
    class Camera:
        def get_latest_jpegs(self):
            return [
                (
                    "1",
                    "other",
                    cv2.imencode(".jpg", np.zeros((100, 100, 3), np.uint8))[1].tobytes(),
                ),
                ("2", "tube", cv2.imencode(".jpg", tube_image())[1].tobytes()),
            ]

    result = pipeline.measure_meniscus(Camera(), "tube", 100)
    out = result.outputs
    assert result.successful and out["detected"] and not out["allow_grasp"]
    assert 0 < out["fill_percent"] < 100
    assert out["volume_ml"] == pytest.approx(out["fill_percent"] * 0.015)
    assert out["liquid_height_px"] == out["tube_bottom"] - out["meniscus_y"]
    assert out["bbox"][1] + out["meniscus_y"] == pytest.approx(225, abs=6)
    assert pipeline.inspect_frame(tube_image(), 0).outputs["allow_grasp"] is True


@pytest.mark.parametrize("found,reason", [(False, "tube_not_found"), (True, "meniscus_not_found")])
def test_no_measurement_is_unknown_not_zero(monkeypatch, found, reason):
    if found:
        monkeypatch.setattr(pipeline, "detect_tube_opencv", lambda *args, **kw: (15, 20, 85, 150))
    result = pipeline.inspect_frame(np.full((200, 200, 3), 240, np.uint8))
    assert result.successful
    assert result.outputs["reason"] == reason
    assert result.outputs["detected"] is False and result.outputs["allow_grasp"] is False
    assert result.outputs["volume_ml"] is None and result.outputs["liquid_height_px"] is None


def test_invalid_frame_is_not_a_negative_observation():
    with pytest.raises(ValueError, match="BGR"):
        pipeline.inspect_frame(np.zeros((20, 20), np.uint8))
