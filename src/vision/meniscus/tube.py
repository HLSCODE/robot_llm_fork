"""Local tube detection adapted from ep-tube-meniscus (SIAT / Wens Group)."""

from __future__ import annotations

import cv2
import numpy as np


def pad_box_tube(
    box: tuple[int, int, int, int],
    shape: tuple[int, ...],
    padding: float,
    padding_bottom: float | None = None,
) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = box
    h, w = shape[:2]
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    px = int(round(bw * padding))
    py_top = int(round(bh * padding))
    py_bot = int(round(bh * (padding_bottom if padding_bottom is not None else padding)))
    return (
        max(0, x1 - px),
        max(0, y1 - py_top),
        min(w, x2 + px),
        min(h, y2 + py_bot),
    )


def _grip_exclude_mask(bgr: np.ndarray, skin: np.ndarray) -> np.ndarray:
    """背光图握持区：仅图像**上半段**合并肤色 + 无透光暗块，避免削掉整根管壁边缘。"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    exclude = skin.copy()
    upper_h = max(32, int(h * 0.42))
    gray_u = gray[:upper_h, :]
    skin_u = skin[:upper_h, :]
    x0, x1 = w // 4, (3 * w) // 4
    band = gray_u[:, x0:x1].astype(np.float32)
    col_bright = cv2.GaussianBlur(band, (7, 17), 0)
    col_full = np.zeros_like(gray_u, dtype=np.float32)
    col_full[:, x0:x1] = col_bright
    solid = (gray_u.astype(np.float32) < 95) & (col_full < 118)
    solid = solid.astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    solid = cv2.morphologyEx(solid, cv2.MORPH_CLOSE, kernel, iterations=1)
    top_exclude = cv2.bitwise_or(skin_u, solid)
    exclude[:upper_h, :] = top_exclude
    return exclude


def _tube_center_signal(bgr: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """管心透光或有色液体（粉/蓝等）均视为有效管身信号。"""
    x1, y1, x2, y2 = box
    patch = bgr[y1:y2, x1:x2]
    if patch.size == 0:
        return 0.0
    h, w = patch.shape[:2]
    c0, c1 = int(w * 0.32), int(w * 0.68)
    if c1 <= c0:
        return 0.0
    center = patch[:, c0:c1]
    gray = cv2.cvtColor(center, cv2.COLOR_BGR2GRAY)
    bright = float((gray > 165).mean())
    hsv = cv2.cvtColor(center, cv2.COLOR_BGR2HSV)
    colored = float((hsv[:, :, 1] > 22).mean())
    return max(bright, colored * 0.9)


def _dark_grip_ratio(bgr: np.ndarray, box: tuple[int, int, int, int]) -> float:
    x1, y1, x2, y2 = box
    patch = bgr[y1:y2, x1:x2]
    if patch.size == 0:
        return 1.0
    h = patch.shape[0]
    top = patch[: max(1, int(h * 0.24)), :]
    gray = cv2.cvtColor(top, cv2.COLOR_BGR2GRAY)
    return float((gray < 95).mean())


def _is_solid_black_block(bgr: np.ndarray, box: tuple[int, int, int, int]) -> bool:
    """背光图：实心黑块（手指剪影等）不要；EP 管应有透光亮带或明显有色液柱。"""
    x1, y1, x2, y2 = box
    patch = bgr[y1:y2, x1:x2]
    if patch.size == 0:
        return True
    h, w = patch.shape[:2]
    if h < 12 or w < 8:
        return True
    gray_all = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    dark_frac = float((gray_all < 100).mean())
    c0, c1 = int(w * 0.30), int(w * 0.70)
    if c1 <= c0:
        return dark_frac > 0.55
    center = patch[:, c0:c1]
    gray = cv2.cvtColor(center, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(center, cv2.COLOR_BGR2HSV)
    val = hsv[:, :, 2]
    sat = hsv[:, :, 1]
    mean_gray = float(gray.mean())
    bright_frac = float((gray > 145).mean())
    mean_val = float(val.mean())
    mean_sat = float(sat.mean())
    colored_frac = float(((sat > 28) & (val > 55)).mean())
    # 整块偏黑 + 管心几乎不亮 → 不要
    if dark_frac > 0.62 and bright_frac < 0.26 and colored_frac < 0.35:
        return True
    if dark_frac > 0.50 and mean_gray < 105:
        return True
    if mean_gray < 112 and bright_frac < 0.22 and mean_sat < 48:
        return True
    if mean_val < 95 and bright_frac < 0.18:
        return True
    return False


def _is_finger_slit_occlusion(bgr: np.ndarray, box: tuple[int, int, int, int]) -> bool:
    """窄缝/竖条里手指：两侧暗、中间亮；背光 EP 管则整幅都偏亮。"""
    x1, y1, x2, y2 = box
    patch = bgr[y1:y2, x1:x2]
    h, w = patch.shape[:2]
    if h < 24 or w < 10:
        return True
    band = patch[int(h * 0.15) : int(h * 0.88)]
    gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    core = float(gray[:, int(w * 0.38) : int(w * 0.62)].mean())
    lw = float(gray[:, : max(1, int(w * 0.18))].mean())
    rw = float(gray[:, max(0, int(w * 0.82)) :].mean())
    wing = min(lw, rw)
    if wing < 95 and core > 148 and (core - wing) > 28:
        return True
    return wing < 88 and core > 155 and (core - wing) > 35


def _is_uniform_bright_slab(bgr: np.ndarray, box: tuple[int, int, int, int], img_h: int) -> bool:
    """整段灰亮、上下差不多：常见于窄条里的手指，不是透光 EP 管。"""
    x1, y1, x2, y2 = box
    bh = y2 - y1
    if bh < img_h * 0.32:
        return False
    patch = bgr[y1:y2, x1:x2]
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    h = gray.shape[0]
    top = float(gray[: max(1, int(h * 0.25))].mean())
    bot = float(gray[int(h * 0.70) :].mean())
    diff = bot - top
    if top > 135 and bot > 168 and abs(diff) < 18:
        return True
    return top > 128 and bot < 172 and diff < 26


def _score_tube_box(
    bgr: np.ndarray, box: tuple[int, int, int, int], img_h: int, img_w: int
) -> float:
    x1, y1, x2, y2 = box
    bw, bh = max(1, x2 - x1), max(1, y2 - y1)
    min_bw = max(40, int(img_w * 0.12))
    if bh < img_h * 0.14 or bw < min_bw:
        return -1.0
    aspect = bh / bw
    if aspect < 1.35 or aspect > 14.0:
        return -1.0
    cx = (x1 + x2) / 2.0
    if abs(cx - img_w / 2) > img_w * 0.22:
        return -1.0
    if _is_solid_black_block(bgr, box):
        return -1.0
    if _is_finger_slit_occlusion(bgr, box):
        return -1.0
    if _is_uniform_bright_slab(bgr, box, img_h):
        return -1.0
    signal = _tube_center_signal(bgr, box)
    grip = _dark_grip_ratio(bgr, box)
    if signal < 0.10:
        return -1.0
    if signal < 0.24 and grip > 0.65:
        return -1.0
    if bw / img_w > 0.42:
        return -1.0
    if y2 < img_h * 0.42:
        return -1.0
    center = 1.0 - min(1.0, abs(cx - img_w / 2) / (img_w / 2))
    return aspect * 0.22 + (bh / img_h) * 1.15 + signal * 2.8 + center * 0.75 - grip * 0.55


def _build_tube_edges(gray: np.ndarray, exclude: np.ndarray) -> np.ndarray:
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    mean = float(np.mean(blur))
    if mean > 125:
        grad = cv2.morphologyEx(blur, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
        e_lo = cv2.Canny(blur, 12, 48)
        _, e_grad = cv2.threshold(grad, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        edges = cv2.bitwise_or(e_lo, e_grad)
    else:
        edges = cv2.Canny(blur, 30, 100)
    edges[exclude > 0] = 0
    return edges


def _box_from_vertical_walls(
    gray: np.ndarray, exclude: np.ndarray, w: int, h: int
) -> tuple[int, int, int, int] | None:
    """淡管缘 / 过曝图：用竖向 Sobel 找左右壁。"""
    y0, y1 = int(h * 0.06), int(h * 0.94)
    x_lo, x_hi = int(w * 0.10), int(w * 0.90)
    if x_hi - x_lo < 40 or y1 - y0 < int(h * 0.2):
        return None
    band: np.ndarray = gray[y0:y1, x_lo:x_hi].astype(np.float32)
    ex = exclude[y0:y1, x_lo:x_hi]
    band[ex > 0] = 255.0
    sx = np.abs(cv2.Sobel(band, cv2.CV_32F, 1, 0, ksize=5))
    col = sx.sum(axis=0)
    if col.size < 16:
        return None
    col = np.convolve(col, np.ones(11, dtype=np.float32) / 11.0, mode="same")
    mid = len(col) // 2
    if mid < 8:
        return None
    xl = x_lo + int(np.argmax(col[:mid]))
    xr = x_lo + mid + int(np.argmax(col[mid:]))
    bw = xr - xl
    if bw < max(20, int(w * 0.07)) or bw > int(w * 0.40):
        return None
    cx = (xl + xr) / 2.0
    if abs(cx - w / 2.0) > w * 0.22:
        return None
    return (xl, y0, xr, y1)


def _iter_nonskin_blob_boxes(
    gray: np.ndarray, exclude: np.ndarray, w: int, h: int
) -> list[tuple[int, int, int, int]]:
    bright = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    fg = cv2.bitwise_not(bright)
    fg[exclude > 0] = 0
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, kernel, iterations=1)
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, kernel, iterations=2)
    contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[tuple[int, int, int, int]] = []
    for contour in contours:
        x, y, bw, bh = cv2.boundingRect(contour)
        if bh < h * 0.16 or bw < 10:
            continue
        if bh / max(bw, 1) < 1.45:
            continue
        cx = x + bw / 2
        if abs(cx - w / 2) > w * 0.32:
            continue
        if y < h * 0.06 and bh < h * 0.38:
            continue
        boxes.append((x, y, x + bw, y + bh))
    return boxes


def _pick_best_tube_box(
    bgr: np.ndarray,
    candidates: list[tuple[int, int, int, int]],
    img_h: int,
    img_w: int,
    min_score: float = 1.05,
) -> tuple[tuple[int, int, int, int], float] | None:
    scored: list[tuple[tuple[int, int, int, int], float]] = []
    for box in candidates:
        s = _score_tube_box(bgr, box, img_h, img_w)
        if s >= min_score:
            scored.append((box, s))
    if not scored:
        fallback: list[tuple[tuple[int, int, int, int], float]] = []
        for box in candidates:
            s = _score_tube_box(bgr, box, img_h, img_w)
            if s > 0:
                fallback.append((box, s))
        if fallback:
            best_box, best_score = max(fallback, key=lambda t: t[1])
            if best_score >= 0.72:
                conf = float(min(0.88, max(0.42, best_score / 3.2)))
                return best_box, conf
        return None
    max_s = max(s for _, s in scored)
    # 分数接近的候选里取更高的框，避免只框到管身中段（手指过滤后常见）
    near = [(box, s) for box, s in scored if s >= max_s * 0.88]
    best_box, best_score = max(near, key=lambda t: (t[1], t[0][3] - t[0][1]))
    conf = float(min(0.92, max(0.45, best_score / 3.2)))
    return best_box, conf


def _padded_rect_aabb(
    rect: tuple[tuple[float, float], tuple[float, float], float],
    img_h: int,
    img_w: int,
    y_max: int,
    padding: float,
) -> tuple[tuple[int, int, int, int], np.ndarray, float]:
    center, size, angle = rect
    size, angle = _make_height_major(size, angle)
    pad_w = 1.0 + padding + 0.22
    raw_h = size[1]
    raw_ratio = raw_h / max(1, img_h)
    if raw_ratio < 0.28:
        pad_h = 1.0 + padding + 0.48
        cy_shift = raw_h * 0.14
    elif raw_ratio < 0.36:
        pad_h = 1.0 + padding + 0.34
        cy_shift = raw_h * 0.10
    else:
        pad_h = 1.0 + padding + 0.28
        cy_shift = raw_h * 0.08
    size = (max(12.0, size[0] * pad_w), max(24.0, size[1] * pad_h))
    center = (center[0], center[1] + cy_shift)
    corners = cv2.boxPoints((center, size, angle)).astype(np.float32)
    aabb = _aabb_from_points(corners, img_w, y_max)
    return aabb, corners, float(angle)


def detect_tube_opencv(
    image: np.ndarray,
    padding: float = 0.10,
    padding_bottom: float | None = None,
) -> tuple[int, int, int, int] | None:
    h, w = image.shape[:2]
    y_bottom = int(h * 0.92)
    roi = image[:y_bottom]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    skin = _skin_mask(roi)
    exclude = _grip_exclude_mask(roi, skin)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 30, 100)
    edges[exclude > 0] = 0
    rect = _rotated_rect_from_edges(edges, w, y_bottom)
    if rect is None:
        edges = _build_tube_edges(gray, exclude)
        rect = _rotated_rect_from_edges(edges, w, y_bottom)

    candidates: list[tuple[int, int, int, int]] = []
    if rect is not None:
        aabb_rect, _, _ = _padded_rect_aabb(rect, h, w, h, padding)
        candidates.append(aabb_rect)
        center, size, angle = rect
        size, angle = _make_height_major(size, angle)
        raw_corners = cv2.boxPoints((center, size, angle)).astype(np.float32)
        candidates.append(_aabb_from_points(raw_corners, w, y_bottom))

    blob_boxes = _iter_nonskin_blob_boxes(gray, exclude, w, y_bottom)
    candidates.extend(blob_boxes)
    if rect is None and not blob_boxes:
        wall = _box_from_vertical_walls(gray, exclude, w, y_bottom)
        if wall is not None:
            candidates.append(wall)

    picked = _pick_best_tube_box(image, candidates, h, w)
    if picked is None:
        return None
    aabb, _ = picked
    if (
        _is_solid_black_block(image, aabb)
        or _is_finger_slit_occlusion(image, aabb)
        or _is_uniform_bright_slab(image, aabb, h)
    ):
        return None
    if rect is not None:
        padded_aabb, _, _ = _padded_rect_aabb(rect, h, w, h, padding)
        pad_score = _score_tube_box(image, padded_aabb, h, w)
        if pad_score >= 1.05:
            aabb = padded_aabb

    return pad_box_tube(aabb, image.shape, padding, padding_bottom)


def _skin_mask(bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    m1 = cv2.inRange(hsv, np.array([0, 25, 40]), np.array([30, 220, 255]))
    m2 = cv2.inRange(hsv, np.array([155, 25, 40]), np.array([180, 220, 255]))
    skin = cv2.bitwise_or(m1, m2)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (13, 13))
    skin = cv2.morphologyEx(skin, cv2.MORPH_CLOSE, kernel, iterations=1)
    skin = cv2.dilate(skin, kernel, iterations=1)
    return skin


def _rotated_rect_from_edges(
    edges: np.ndarray, w: int, h: int
) -> tuple[tuple[float, float], tuple[float, float], float] | None:
    vkernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 17))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, vkernel)
    lines = cv2.HoughLinesP(
        closed,
        1,
        np.pi / 180,
        threshold=24,
        minLineLength=int(h * 0.14),
        maxLineGap=32,
    )
    if lines is None:
        return None
    pts = []
    for x1, y1, x2, y2 in lines[:, 0]:
        dx, dy = int(x2 - x1), int(y2 - y1)
        length = max(1.0, float((dx * dx + dy * dy) ** 0.5))
        if abs(dy) / length < 0.70:
            continue
        cx = (x1 + x2) / 2.0
        if abs(cx - w / 2) > w * 0.38:
            continue
        n = max(4, int(length / 8))
        for t in np.linspace(0.0, 1.0, n):
            pts.append((x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    if len(pts) < 8:
        return None
    arr = np.array(pts, dtype=np.float32)
    rect = cv2.minAreaRect(arr)
    (cx, cy), (rw, rh), angle = rect
    long_side = max(rw, rh)
    short_side = min(rw, rh)
    if long_side < h * 0.16:
        return None
    if short_side < 8:
        short_side = max(12.0, long_side * 0.28)
        if rw >= rh:
            rw, rh = long_side, short_side
        else:
            rw, rh = short_side, long_side
    if short_side / max(long_side, 1) < 0.18:
        short_side = long_side * 0.30
        if rw >= rh:
            rh = short_side
        else:
            rw = short_side
    return (float(cx), float(cy)), (float(rw), float(rh)), float(angle)


def _make_height_major(
    size: tuple[float, float], angle: float
) -> tuple[tuple[float, float], float]:
    width, height = size
    if width > height:
        return (height, width), angle + 90.0
    return (width, height), angle


def _aabb_from_points(corners: np.ndarray, w: int, h: int) -> tuple[int, int, int, int]:
    xs = corners[:, 0]
    ys = corners[:, 1]
    x1 = max(0, int(np.floor(xs.min())))
    y1 = max(0, int(np.floor(ys.min())))
    x2 = min(w, int(np.ceil(xs.max())))
    y2 = min(h, int(np.ceil(ys.max())))
    return x1, y1, x2, y2
