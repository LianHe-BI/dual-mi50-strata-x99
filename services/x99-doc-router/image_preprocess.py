"""Dual-channel image preprocessing and clean original-color chart cropping.

Channel A (OCR & Table): Illumination normalization, isolated impulse noise removal, and Hough deskew
(computed lazily only after Tier-2 selects pipeline_ocr).
Channel B (Charts / Figures for Qwen4 VLM): Strictly cropped from the original untouched color image
(optionally gentle INTER_CUBIC deskew only), with adjacent sub-figure + caption merging and padding.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import math
from typing import Any

import cv2
import numpy as np

from config import RouterThresholds


@dataclass
class ImageQualityMetrics:
    width: int
    height: int
    pixels: int
    aspect_ratio: float
    median_luma: float
    shadow_std: float
    laplacian_var: float
    salt_pepper_ratio: float
    skew_deg: float
    needs_dual_channel: bool


def measure_image_quality(img_bgr: np.ndarray, th: RouterThresholds) -> ImageQualityMetrics:
    h, w = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    med_luma = float(np.median(gray))

    # Downscale to <= 900px long side for fast (<15 ms) quality feature measurement
    scale = min(1.0, 900.0 / max(1, max(w, h)))
    small = cv2.resize(gray, (max(16, int(w * scale)), max(16, int(h * scale))), interpolation=cv2.INTER_AREA)

    # Background uneven illumination / shadow check via 4x4 grid of 90th-percentile local background brightness
    sh, sw = small.shape[:2]
    bg_vals: list[float] = []
    for r in range(4):
        for c in range(4):
            patch = small[r * sh // 4 : (r + 1) * sh // 4, c * sw // 4 : (c + 1) * sw // 4]
            if patch.size:
                bg_vals.append(float(np.percentile(patch, 90)))
    shadow_std = float(np.std(bg_vals)) if bg_vals else 0.0

    # High-frequency sharpness / noise variance
    lap_var = float(cv2.Laplacian(small, cv2.CV_64F).var())

    # Isolated impulse (salt-and-pepper) noise detector: ignores connected 1px text strokes!
    med3 = cv2.medianBlur(small, 3)
    k3 = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.uint8)
    dark_nb = cv2.filter2D((small <= 80).astype(np.uint8), -1, k3)
    bright_nb = cv2.filter2D((small >= 180).astype(np.uint8), -1, k3)
    pepper = (small <= 15) & (med3 >= 120) & (dark_nb <= 1)
    salt = (small >= 245) & (med3 <= 140) & (bright_nb <= 1)
    salt_pepper_ratio = float(np.mean(pepper | salt))

    # Horizontal text-line skew estimation via HoughLinesP (normalizing segment direction dx >= 0)
    edges = cv2.Canny(med3, 50, 150)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180.0, threshold=70, minLineLength=max(40, sw // 12), maxLineGap=10)
    skew_deg = 0.0
    if lines is not None:
        angles: list[float] = []
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            dx = float(x2 - x1)
            dy = float(y2 - y1)
            if dx < 0:
                dx, dy = -dx, -dy
            ang = math.degrees(math.atan2(dy, dx))
            if -20.0 <= ang <= 20.0:
                angles.append(ang)
        if len(angles) >= 5:
            skew_deg = float(np.median(angles))

    needs_dual = (
        abs(skew_deg) >= th.skew_trigger_deg
        or (med_luma >= 90.0 and shadow_std >= th.shadow_std_trigger)
        or salt_pepper_ratio >= th.salt_pepper_trigger
    )
    return ImageQualityMetrics(
        width=int(w),
        height=int(h),
        pixels=int(w * h),
        aspect_ratio=round(float(w) / max(1.0, float(h)), 3),
        median_luma=round(med_luma, 1),
        shadow_std=round(shadow_std, 2),
        laplacian_var=round(lap_var, 1),
        salt_pepper_ratio=round(salt_pepper_ratio, 5),
        skew_deg=round(skew_deg, 2),
        needs_dual_channel=needs_dual,
    )


def rotate_image_clean(img_bgr: np.ndarray, angle_deg: float, border_bgr: tuple[int, int, int] = (255, 255, 255)) -> np.ndarray:
    if abs(angle_deg) < 0.8:
        return img_bgr
    h, w = img_bgr.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle_deg, 1.0)
    return cv2.warpAffine(img_bgr, M, (w, h), flags=cv2.INTER_CUBIC, borderValue=border_bgr)


def align_color_image(img_bgr: np.ndarray, q: ImageQualityMetrics, th: RouterThresholds) -> np.ndarray:
    """Apply gentle INTER_CUBIC deskew ONLY if page is significantly rotated; preserves clean RGB colors."""
    deskew_angle = q.skew_deg if abs(q.skew_deg) >= th.skew_trigger_deg else 0.0
    return rotate_image_clean(img_bgr, deskew_angle, border_bgr=(255, 255, 255))


def build_ocr_channel(color_aligned: np.ndarray, q: ImageQualityMetrics, th: RouterThresholds) -> np.ndarray:
    """Channel A enhancement for OCR/Table (called lazily ONLY after Tier-2 selects pipeline_ocr)."""
    if not q.needs_dual_channel:
        return color_aligned

    gray = cv2.cvtColor(color_aligned, cv2.COLOR_BGR2GRAY)
    if q.median_luma >= 90.0 and q.shadow_std >= th.shadow_std_trigger:
        bg = cv2.GaussianBlur(gray, (0, 0), sigmaX=35, sigmaY=35)
        work = np.clip((gray.astype(np.float32) / np.maximum(bg.astype(np.float32), 1.0)) * 245.0, 0, 255).astype(np.uint8)
    else:
        work = gray

    if q.salt_pepper_ratio >= th.salt_pepper_trigger:
        work = cv2.medianBlur(work, 3)
    else:
        work = cv2.bilateralFilter(work, d=5, sigmaColor=25, sigmaSpace=25)

    return cv2.cvtColor(work, cv2.COLOR_GRAY2BGR)


def _boxes_close_or_overlap(a: list[float], b: list[float], gap_x: float, gap_y: float) -> bool:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    return not (ax2 + gap_x < bx1 or bx2 + gap_x < ax1 or ay2 + gap_y < by1 or by2 + gap_y < ay1)


def merge_figure_and_caption_boxes(
    boxes: list[list[float]],
    class_names: list[str],
    img_w: int,
    img_h: int,
    th: RouterThresholds,
) -> list[dict[str, Any]]:
    """Cluster adjacent figure/chart panels and absorb nearby figure_title/figure_caption boxes.

    Returns ALL merged clusters (untruncated) so Tier-2 multi-crop latency-inversion guard sees the true count;
    crop_clean_charts_from_color() applies the max_crops_per_page cap during pipeline_ocr execution.
    """
    fig_items: list[dict[str, Any]] = []
    cap_items: list[list[float]] = []

    for b, n in zip(boxes, class_names):
        nl = str(n).lower()
        x1, y1, x2, y2 = [float(v) for v in b[:4]]
        if x2 <= x1 or y2 <= y1:
            continue
        if nl in ("chart", "image", "figure", "figure_panel"):
            if (x2 - x1) >= th.min_crop_w and (y2 - y1) >= th.min_crop_h:
                fig_items.append({"box": [x1, y1, x2, y2], "pure_fig_boxes": [[x1, y1, x2, y2]], "labels": [nl]})
        elif nl in ("figure_title", "figure_caption", "vision_footnote"):
            cap_items.append([x1, y1, x2, y2])

    if not fig_items:
        return []

    gap_x = img_w * th.crop_merge_gap_ratio
    gap_y = img_h * th.crop_merge_gap_ratio

    merged = list(fig_items)
    changed = True
    while changed:
        changed = False
        out: list[dict[str, Any]] = []
        used = [False] * len(merged)
        for i in range(len(merged)):
            if used[i]:
                continue
            cur_box = list(merged[i]["box"])
            cur_pure = list(merged[i]["pure_fig_boxes"])
            cur_labels = list(merged[i]["labels"])
            used[i] = True
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                if _boxes_close_or_overlap(cur_box, merged[j]["box"], gap_x, gap_y):
                    bj = merged[j]["box"]
                    cur_box = [min(cur_box[0], bj[0]), min(cur_box[1], bj[1]), max(cur_box[2], bj[2]), max(cur_box[3], bj[3])]
                    cur_pure.extend(merged[j]["pure_fig_boxes"])
                    cur_labels.extend(merged[j]["labels"])
                    used[j] = True
                    changed = True
            out.append({"box": cur_box, "pure_fig_boxes": cur_pure, "labels": sorted(set(cur_labels))})
        merged = out

    for cap in cap_items:
        best_i = -1
        best_dist = 1e9
        for i, m in enumerate(merged):
            mb = m["box"]
            h_ov = min(mb[2], cap[2]) - max(mb[0], cap[0])
            if h_ov < min(mb[2] - mb[0], cap[2] - cap[0]) * 0.25:
                continue
            v_gap = max(0.0, max(cap[1] - mb[3], mb[1] - cap[3]))
            if v_gap <= img_h * 0.05 and v_gap < best_dist:
                best_dist = v_gap
                best_i = i
        if best_i >= 0:
            mb = merged[best_i]["box"]
            merged[best_i]["box"] = [min(mb[0], cap[0]), min(mb[1], cap[1]), max(mb[2], cap[2]), max(mb[3], cap[3])]

    for m in merged:
        b = m["box"]
        m["area"] = (b[2] - b[0]) * (b[3] - b[1])
    merged.sort(key=lambda m: m["area"], reverse=True)
    return merged


def resize_crop_if_needed(crop_bgr: np.ndarray, max_dim: int) -> np.ndarray:
    ch, cw = crop_bgr.shape[:2]
    if max(cw, ch) > max_dim:
        sc = max_dim / float(max(cw, ch))
        return cv2.resize(crop_bgr, (max(1, int(cw * sc)), max(1, int(ch * sc))), interpolation=cv2.INTER_AREA)
    return crop_bgr


def crop_clean_charts_from_color(
    color_bgr: np.ndarray,
    merged_figs: list[dict[str, Any]],
    page_label: str,
    th: RouterThresholds,
) -> list[dict[str, Any]]:
    """Crop up to max_crops_per_page clean RGB chart/figure images with padding and max_crop_dim cap."""
    h, w = color_bgr.shape[:2]
    # merged_figs is sorted by area descending; cap to max_crops_per_page then sort top-to-bottom
    kept = list(merged_figs[: th.max_crops_per_page])
    kept.sort(key=lambda m: (m["box"][1], m["box"][0]))

    crops: list[dict[str, Any]] = []
    for idx, fig in enumerate(kept, 1):
        x1, y1, x2, y2 = fig["box"]
        bw, bh = x2 - x1, y2 - y1
        pad_x = bw * th.crop_pad_ratio
        pad_y = bh * th.crop_pad_ratio
        ix1 = max(0, int(math.floor(x1 - pad_x)))
        iy1 = max(0, int(math.floor(y1 - pad_y)))
        ix2 = min(w, int(math.ceil(x2 + pad_x)))
        iy2 = min(h, int(math.ceil(y2 + pad_y)))
        crop = color_bgr[iy1:iy2, ix1:ix2]
        if crop.size == 0:
            continue
        crop = resize_crop_if_needed(crop, th.max_crop_dim)
        ch, cw = crop.shape[:2]
        ok, buf = cv2.imencode(".png", crop)
        if not ok:
            continue
        b64 = base64.b64encode(buf.tobytes()).decode("ascii")
        crops.append({
            "id": f"{page_label}#fig{idx}",
            "labels": fig["labels"],
            "bbox": [ix1, iy1, ix2, iy2],
            "width": int(cw),
            "height": int(ch),
            "data_url": f"data:image/png;base64,{b64}",
        })
    return crops
