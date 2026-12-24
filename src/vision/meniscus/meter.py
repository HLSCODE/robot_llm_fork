"""SAM3 tube and visible surface-band measurement adapted from right_arm_liquid."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True, slots=True)
class Segment:
    prompt: str
    score: float
    mask: NDArray[np.bool_]


@dataclass(frozen=True, slots=True)
class Level:
    tube: Segment
    liquid: Segment
    tip: int
    surface: float
    diameter: float

    @property
    def height(self) -> float:
        return self.tip - self.surface


class Sam3Segmenter:
    """Encode each image just once, then reuse its features for text prompts."""

    def __init__(self, weights: Path) -> None:
        if not (weights / "model.safetensors").is_file():
            raise FileNotFoundError(f"缺少 SAM3 权重 {weights / 'model.safetensors'}")

        import torch
        from transformers import Sam3Model, Sam3Processor

        self._torch = torch
        self._processor = Sam3Processor.from_pretrained(weights, local_files_only=True)
        self._model = Sam3Model.from_pretrained(weights, local_files_only=True).eval()

    def encode(self, image: NDArray[np.uint8]) -> Callable[[str], list[Segment]]:
        with self._torch.inference_mode():
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            data = self._processor(images=rgb, return_tensors="pt")
            features = self._model.get_vision_features(pixel_values=data.pixel_values)

        def query(prompt: str) -> list[Segment]:
            with self._torch.inference_mode():
                tokens = self._processor(text=prompt, return_tensors="pt")
                output = self._model(vision_embeds=features, **tokens)
                result = self._processor.post_process_instance_segmentation(
                    output, threshold=0.30, mask_threshold=0.50, target_sizes=[image.shape[:2]]
                )[0]
                return [
                    Segment(prompt, float(score), mask.numpy().astype(bool))
                    for score, mask in zip(result["scores"], result["masks"])
                ]

        return query


def _main_component(segment: Segment) -> Segment | None:
    count, components, stats, _ = cv2.connectedComponentsWithStats(segment.mask.astype(np.uint8))
    if count < 2:
        return None
    idx = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
    return Segment(segment.prompt, segment.score, components == idx)


def _select_tube(segments: Iterable[Segment]) -> Segment | None:
    candidates: list[tuple[float, Segment]] = []
    for segment in segments:
        tube = _main_component(segment)
        if tube is None:
            continue
        rows, cols = tube.mask.shape
        x, y, w, h = cv2.boundingRect(tube.mask.astype(np.uint8))
        if h < max(60, rows * 0.09) or not 1.5 <= h / w <= 7:
            continue
        if y + h >= rows - 1 or x < 1 or x + w >= cols - 1:
            continue
        dx = (x + 0.5 * w) / cols - 0.5
        dy = (y + 0.5 * h) / rows - 0.5
        rank = tube.score * h / (1 + 4 * (dx**2 + dy**2))
        candidates.append((rank, tube))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _measure_band(
    image: NDArray[np.uint8], tube: Segment, segments: Iterable[Segment]
) -> Level | None:
    """Exclude the swab and walls by comparing each column above and below the band."""
    _, y, _, h = cv2.boundingRect(tube.mask.astype(np.uint8))
    widths = tube.mask.sum(axis=1)
    diameter = float(np.median(widths[y + int(h * 0.30) : y + int(h * 0.48)]))
    if diameter < 10:
        return None
    tip = int(np.flatnonzero(widths >= 0.08 * diameter)[-1])
    offset = round(0.25 * diameter)
    levels: list[Level] = []
    for candidate in sorted(segments, key=lambda s: s.score, reverse=True):
        band = _main_component(candidate)
        if band is None:
            continue
        overlap = band.mask & tube.mask
        _, top, w, depth = cv2.boundingRect(overlap.astype(np.uint8))
        if overlap.sum() < 0.9 * band.mask.sum() or top < y + 0.22 * h:
            continue
        if w < 0.40 * diameter or w < 2 * depth or depth > 0.42 * diameter:
            continue
        xs = np.flatnonzero(overlap.any(axis=0))
        upper = overlap[:, xs].argmax(axis=0)
        lower = len(overlap) - 1 - overlap[::-1, xs].argmax(axis=0)
        ys = np.rint((upper + lower) / 2).astype(int)
        if ys.min() - offset < y or ys.max() + offset > tip:
            continue
        valid = tube.mask[ys - offset, xs] & tube.mask[ys + offset, xs]
        b, g, r = image[ys, xs].astype(np.int16).T
        valid &= (r - b >= 14) & (g - b >= 6)
        for row in (ys - offset, ys + offset):
            bb, gg, rr = image[row, xs].astype(np.int16).T
            valid &= (r - b >= rr - bb + 10) & (g >= gg + 5)
        if valid.sum() < 0.18 * diameter or np.ptp(ys[valid]) > 0.18 * diameter:
            continue
        surface = float(np.median(ys[valid]))
        visible = np.zeros_like(overlap)
        visible[:, xs[valid]] = overlap[:, xs[valid]]
        levels.append(
            Level(tube, Segment(band.prompt, band.score, visible), tip, surface, diameter)
        )

    if not levels or any(
        abs(level.surface - levels[0].surface) > 0.10 * diameter for level in levels
    ):
        return None
    return levels[0]


def detect(
    image: NDArray[np.uint8], segmenter: Sam3Segmenter
) -> tuple[Level | None, str | None, int]:
    """Return the measurement, missing-observation reason, and SAM3 prompt count."""
    query = segmenter.encode(image)
    count = 0
    for text in ("test tube", "centrifuge tube"):
        count += 1
        tube = _select_tube(query(text))
        if tube is not None:
            break
    else:
        return None, "tube_not_found", count

    x, y, w, h = cv2.boundingRect(tube.mask.astype(np.uint8))
    roi = np.s_[max(0, y - h // 16) : y + h + h // 16, max(0, x - w // 3) : x + w + w // 3]
    query = segmenter.encode(image[roi])
    bands: list[Segment] = []
    for text in ("yellow stripe", "horizontal line"):
        count += 1
        for region in query(text):
            mask = np.zeros_like(tube.mask)
            mask[roi] = region.mask
            bands.append(Segment(text, region.score, mask))
    level = _measure_band(image, tube, bands)
    return level, "meniscus_not_found" if level is None else None, count
