"""Exercise the right-arm measurement with deterministic SAM masks and no hardware."""

from importlib import import_module
import json

import pytest

from src.configuration.settings import VisionSettings
from src.domain.execution_context import ExecutionContext
from src.vision.service import VisionService

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")
pipeline = import_module("src.vision.meniscus.pipeline")
Segment = import_module("src.vision.meniscus.meter").Segment


class Camera:
    def __init__(self, frame):
        self.frame = frame

    def get_latest_jpegs(self):
        def jpeg(image):
            return cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 100])[1].tobytes()

        return [("1", "other", jpeg(np.zeros_like(self.frame))), ("2", "right", jpeg(self.frame))]


def tube_frame(*, surface=119, upright=False):
    # After rotation the tube is 40 px wide, with its tip at y=219.
    image = np.zeros((240, 140, 3), np.uint8)
    image[20:220, 50:90] = 120
    image[20:220, 66:74] = (110, 180, 210)  # A vertical swab.
    if surface is not None:
        image[surface - 2 : surface + 3, 54:86] = (90, 180, 210)
    return image if upright else cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)


class Segmenter:
    """Supply candidate masks only. The pipeline still crops and evaluates the pixels."""

    def __init__(self, *, ambiguous=False, second_prompt=False):
        self.ambiguous = ambiguous
        self.second_prompt = second_prompt

    def encode(self, image):
        def query(prompt):
            if prompt in ("test tube", "centrifuge tube"):
                if prompt == "test tube" and self.second_prompt:
                    return []
                return [Segment(prompt, 0.8, image[:, :, 1] > 60)]
            # Return the stripe including the swab. An extra candidate at y=155
            # competes with the primary stripe in the ambiguous case.
            mask = (image[:, :, 1] > 155) & (image[:, :, 0] < 102)
            if self.ambiguous:
                rows = np.arange(len(mask))[:, None]
                mask &= rows < 130 if prompt == "yellow stripe" else rows >= 130
            elif prompt != "yellow stripe":
                return []
            return [Segment(prompt, 0.65, mask)]

        return query


@pytest.fixture
def assets(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/threshold.json").write_text(
        json.dumps({"version": 1, "method": "surface_band", "height_px": 200, "diameter_px": 80})
    )
    return tmp_path


@pytest.fixture
def service(assets):
    settings = VisionSettings(
        meniscus_assets_dir=str(assets),
        vision_debug_save_dir=str(assets / "debug"),
    )
    return VisionService(settings, ExecutionContext())


@pytest.mark.parametrize(
    "upright,surface,height,refill",
    [(False, 119, 100, False), (True, 120, 99, True), (True, 118, 101, False)],
)
def test_selected_camera_height_and_diameter_scaled_threshold(
    monkeypatch, service, upright, surface, height, refill
):
    monkeypatch.setattr(pipeline, "_load_segmenter", lambda _: Segmenter())
    frame = tube_frame(surface=surface, upright=upright)
    result = service.measure_meniscus(Camera(frame), "right", upright)
    out = result.outputs
    assert result.successful and out["detected"] and out["reason"] is None
    assert out["surface_y"] == surface and out["tip_y"] == 219
    assert out["height_px"] == height and out["diameter_px"] == 40
    assert out["reference_height_px"] == 200 and out["threshold_px"] == 100
    assert out["refill"] is refill
    assert out["result"] == ("需要补液" if refill else "不需要补液")
    label = next(
        artifact.path for artifact in result.artifacts if artifact.path.name == "frame.json"
    )
    assert json.loads(label.read_text(encoding="utf-8"))["result"] == out["result"]
    assert out["score"] == 0.65 and out["tube_score"] == 0.8
    assert out["method"] == "surface_band" and out["prompt"] == "yellow stripe"
    assert out["inference_count"] == 3 and out["frames_processed"] == 1


def test_surface_label_is_in_the_camera_coordinates_and_excludes_the_swab(monkeypatch, service):
    monkeypatch.setattr(pipeline, "_load_segmenter", lambda _: Segmenter(second_prompt=True))
    frame = tube_frame()
    result = service.measure_meniscus(Camera(frame), "right")
    assert result.outputs["inference_count"] == 4
    files = {item.path.name: item.path for item in result.artifacts}
    label = json.loads(files["frame.json"].read_text(encoding="utf-8"))
    assert label["surface_axis"] == "x" and label["surface_px"] == 120
    assert label["rotationToUpright"] == 90 and label["shapes"][0]["label"] == "liquid_surface"
    mask = cv2.imread(str(files[label["maskPath"]]), cv2.IMREAD_GRAYSCALE)
    assert mask.shape == frame.shape[:2]
    assert mask[60, 120] == 255 and mask[70, 120] == 0
    assert files[label["imagePath"]].is_file()


@pytest.mark.parametrize("case", ["no_tube", "no_band", "ambiguous"])
def test_no_reliable_observation_never_requests_or_rules_out_refill(monkeypatch, service, case):
    monkeypatch.setattr(
        pipeline, "_load_segmenter", lambda _: Segmenter(ambiguous=case == "ambiguous")
    )
    frame = tube_frame(surface=None, upright=True)
    if case == "no_tube":
        frame[:] = 0
    if case == "ambiguous":
        frame = tube_frame(upright=True)
        frame[153:158, 54:86] = (90, 180, 210)
    result = service.measure_meniscus(Camera(frame), "right", True)
    out = result.outputs
    assert result.successful and not out["detected"]
    assert out["reason"] == ("tube_not_found" if case == "no_tube" else "meniscus_not_found")
    assert out["height_px"] is None and out["threshold_px"] is None
    assert out["refill"] is None and out["result"] is None
    assert out["inference_count"] == (2 if case == "no_tube" else 3)
    assert [artifact.path.name for artifact in result.artifacts] == ["frame.png"]


def test_each_run_keeps_the_selected_frame_before_rotation(monkeypatch, service):
    monkeypatch.setattr(pipeline, "_load_segmenter", lambda _: Segmenter())
    camera = Camera(tube_frame(surface=None))
    first = service.measure_meniscus(camera, "right")
    camera.frame = tube_frame()
    second = service.measure_meniscus(camera, "right")
    assert not first.outputs["detected"] and second.outputs["detected"]
    assert first.metadata["run_id"] != second.metadata["run_id"]
    for result, surface in ((first, None), (second, 119)):
        path, = (item.path for item in result.artifacts if item.path.name == "frame.png")
        assert path.parent.name == result.metadata["run_id"]
        jpeg = Camera(tube_frame(surface=surface)).get_latest_jpegs()[1][2]
        expected = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(cv2.imread(str(path)), expected)


@pytest.mark.parametrize("invalid", [{"height_px": True}, {"diameter_px": 0}, {"method": "other"}])
def test_invalid_calibration_is_an_error_and_never_overwritten(service, assets, invalid):
    path = assets / "data/threshold.json"
    original = json.dumps({**json.loads(path.read_text()), **invalid})
    path.write_text(original)
    with pytest.raises(ValueError, match="基准"):
        service.measure_meniscus(Camera(tube_frame()), "right")
    assert path.read_text() == original
    assert len(list((assets / "debug/meniscus").glob("*/frame.png"))) == 1


def test_missing_local_weights_fail_instead_of_measuring_or_downloading(service, assets):
    with pytest.raises(FileNotFoundError, match="model.safetensors"):
        service.measure_meniscus(Camera(tube_frame()), "right")
    run, = (assets / "debug/meniscus").iterdir()
    assert (run / "frame.png").is_file()
    assert not json.loads((run / "manifest.json").read_text())["successful"]


def test_frame_is_on_disk_before_inference_even_if_inference_fails(monkeypatch, service, assets):
    def fail_inference(image, segmenter):
        assert len(list((assets / "debug/meniscus").glob("*/frame.png"))) == 1
        raise RuntimeError("inference failed")

    monkeypatch.setattr(pipeline, "_load_segmenter", lambda _: Segmenter())
    monkeypatch.setattr(pipeline, "detect", fail_inference)
    with pytest.raises(RuntimeError, match="inference failed"):
        service.measure_meniscus(Camera(tube_frame()), "right")
    run, = (assets / "debug/meniscus").iterdir()
    assert {file.name for file in run.iterdir()} == {"frame.png", "manifest.json"}


def test_invalid_frame_is_not_a_negative_observation():
    with pytest.raises(ValueError, match="BGR"):
        pipeline.inspect_frame(np.zeros((20, 20), np.uint8))


def test_too_small_color_frame_is_saved_but_still_rejected(service, assets):
    with pytest.raises(ValueError, match="32"):
        service.measure_meniscus(Camera(np.zeros((20, 20, 3), np.uint8)), "right")
    run, = (assets / "debug/meniscus").iterdir()
    assert cv2.imread(str(run / "frame.png")).shape == (20, 20, 3)


def test_capture_failure_does_not_save_a_placeholder(monkeypatch, service, assets):
    def no_frame(camera, name):
        raise RuntimeError("capture timeout")

    monkeypatch.setattr(pipeline, "capture_color_frame", no_frame)
    with pytest.raises(RuntimeError, match="capture timeout"):
        service.measure_meniscus(Camera(tube_frame()), "right")
    assert not list((assets / "debug/meniscus").glob("*/frame.png"))
