"""3-Tier Adaptive Document & Vision Router for x99-ts with True Inline Text-Image Interleaving.

Combines:
- Tier 0: Zero-OCR native extractors preserving spatial reading order & normalized coordinates
- Tier 1: Zero-model metadata, intent, byte-bounded LRU cache, small-image & Strata .sve fast-path (<5 ms)
- Tier 2: Haswell-calibrated PP-DocLayoutV3 + OpenCV quality probe (direct_vlm vs lazy dual-channel pipeline_ocr)
- Tier 3: Low-confidence / empty-OCR / collapsed-table safety-net fallback (fallback_vlm / table_fallback)
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import threading
import time
from typing import Any

import cv2
import numpy as np

from config import DocRouterConfig, RouterThresholds
from engines import DocBudgetExceededError, OfflineEnginePool, _box_xyxy, _ioa_box_in_region
from image_preprocess import (
    ImageQualityMetrics,
    align_color_image,
    build_ocr_channel,
    crop_clean_charts_from_color,
    measure_image_quality,
    merge_figure_and_caption_boxes,
    resize_crop_if_needed,
)
from native_parsers import (
    ExtractedImage,
    decode_image_to_bgr_safe,
    format_spatial_position,
    parse_document_native,
)


_VALID_MODES = frozenset({"auto", "direct", "pipeline"})

PIPELINE_INTENT_CUES = (
    "逐字提取", "转markdown", "转成markdown", "提取全部文字", "提取完整表格",
    "ocr", "全量转录", "扫描件识别", "提取公式", "extract all text", "transcribe verbatim",
)
DIRECT_INTENT_CUES = (
    "界面布局", "配色", "哪里歪了", "找不同", "审美", "截图报错", "原图识物",
    "ui review", "visual style", "color palette", "look at this screenshot",
)


@dataclass
class RoutedImageResult:
    label: str
    route: str  # "direct_vlm" | "pipeline_ocr" | "fallback_vlm"
    reason: str
    markdown: str = ""
    crops: list[dict[str, Any]] = field(default_factory=list)
    ordered_blocks: list[dict[str, Any]] = field(default_factory=list)
    atomic_blocks: list[dict[str, Any]] = field(default_factory=list)
    keep_original_image: bool = False
    omitted_crops: int = 0
    features: dict[str, Any] = field(default_factory=dict)
    timings_ms: dict[str, float] = field(default_factory=dict)


@dataclass
class DocumentRouteResult:
    filename: str
    file_kind: str
    primary_route: str
    markdown: str
    images_for_vlm: list[dict[str, Any]] = field(default_factory=list)
    ordered_blocks: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    page_stats: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    budget_summary: dict[str, Any] = field(default_factory=dict)
    total_ms: float = 0.0
    cache_hit: bool = False


_NEGATION_PREFIX_RE = re.compile(
    r"(?:(?:don['’]?t|do\s+not|dont|not|no|without|skip|avoid)\s+(?:(?:do|run|use|perform|apply)\s+)?|(?:不要|不用|别|无需|不必|不走|不做|跳过)\s*(?:做|跑|用|走|执行|进行)?\s*)$"
)


def _cue_pattern(cue: str) -> re.Pattern[str]:
    prefix = r"(?<![a-z0-9_])" if cue[0].isascii() and cue[0].isalnum() else ""
    suffix = r"(?![a-z0-9_])" if cue[-1].isascii() and cue[-1].isalnum() else ""
    return re.compile(prefix + re.escape(cue) + suffix)


_PIPELINE_CUE_RES = tuple(_cue_pattern(c) for c in PIPELINE_INTENT_CUES)
_DIRECT_CUE_RES = tuple(_cue_pattern(c) for c in DIRECT_INTENT_CUES)


def _matches_positive_cue(low: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    for pat in patterns:
        for m in pat.finditer(low):
            before = low[max(0, m.start() - 20):m.start()]
            if _NEGATION_PREFIX_RE.search(before):
                continue
            return True
    return False


def infer_prompt_intent(prompt_text: str) -> str | None:
    low = (prompt_text or "").lower()
    if not low.strip():
        return None
    if _matches_positive_cue(low, _PIPELINE_CUE_RES):
        return "pipeline"
    if _matches_positive_cue(low, _DIRECT_CUE_RES):
        return "direct"
    return None


def normalize_mode(mode: str | None, prompt_text: str = "") -> str:
    eff = (mode or "auto").lower().strip()
    if eff not in _VALID_MODES:
        eff = "auto"
    if eff == "auto":
        hint = infer_prompt_intent(prompt_text)
        if hint in _VALID_MODES:
            eff = hint
    return eff


def _encode_image_data_url(data: bytes, mime: str) -> str:
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _merge_adjacent_text_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for blk in blocks:
        if blk.get("type") == "text":
            txt = str(blk.get("text") or "").strip()
            if not txt:
                continue
            if merged and merged[-1].get("type") == "text":
                merged[-1]["text"] = merged[-1]["text"] + "\n\n" + txt
            else:
                merged.append({"type": "text", "text": txt})
        else:
            merged.append(blk)
    return merged


def _expand_atomic_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for blk in blocks:
        if blk.get("type") == "image":
            anchor = blk.get("_anchor_tag")
            if anchor:
                expanded.append({"type": "text", "text": str(anchor)})
            clean = {k: v for k, v in blk.items() if not k.startswith("_") and k != "page_num"}
            expanded.append(clean)
        else:
            expanded.append(blk)
    return _merge_adjacent_text_blocks(expanded)


def _check_deadline(deadline: float | None, stage: str) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise DocBudgetExceededError(stage)


def _call_pool_with_deadline(fn: Any, *args: Any, deadline: float | None) -> Any:
    _check_deadline(deadline, f"before_{getattr(fn, '__name__', 'pool_call')}")
    if deadline is None:
        return fn(*args)
    if isinstance(getattr(fn, "__self__", None), OfflineEnginePool):
        return fn(*args, deadline=deadline)
    try:
        return fn(*args, deadline=deadline)
    except TypeError as exc:
        if "deadline" not in str(exc):
            raise
        return fn(*args)


def _call_parse_native_with_deadline(
    data: bytes,
    filename: str,
    mime: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None,
):
    if deadline_mono is None:
        return parse_document_native(data, filename, mime, cfg)
    try:
        return parse_document_native(data, filename, mime, cfg, deadline_mono=deadline_mono)
    except TypeError as exc:
        if "deadline_mono" not in str(exc):
            raise
        return parse_document_native(data, filename, mime, cfg)


def _format_page_ranges(pages: list[int]) -> str:
    uniq = sorted({int(p) for p in pages if p is not None and int(p) > 0})
    if not uniq:
        return ""
    spans: list[tuple[int, int]] = []
    start = prev = uniq[0]
    for p in uniq[1:]:
        if p == prev + 1:
            prev = p
        else:
            spans.append((start, prev))
            start = prev = p
    spans.append((start, prev))
    parts = [f"{a}" if a == b else f"{a}–{b}" for a, b in spans]
    return f"第 {'、'.join(parts)} 页"


def _score_visual_candidate(
    source: str,
    source_kind: str,
    labels: list[str],
    width: int,
    height: int,
    bbox_norm: list[float] | None,
    page_area_ratio: float = 0.0,
) -> float:
    """Deterministic multi-factor visual priority score for Stream-2 budget selection."""
    lbls = {str(x).lower() for x in (labels or [])}
    if source == "table_fallback" or "table_fallback" in lbls:
        base = 3.0
    elif source == "fallback_vlm":
        base = 2.5
    elif source == "chart_crop" and "chart" in lbls:
        base = 2.2
    elif source == "chart_crop":
        base = 1.8
    elif source_kind == "vector_chart":
        base = 1.6
    elif source_kind == "scanned_page":
        base = 1.0
    else:
        base = 1.2

    px = max(1, int(width) * int(height))
    res_term = max(0.0, min(1.0, math.log2(max(1.0, px / 60_000.0)) / 5.0))

    cov = float(page_area_ratio or 0.0)
    if cov <= 0.0 and bbox_norm and len(bbox_norm) == 4:
        cov = max(0.0, (float(bbox_norm[2]) - float(bbox_norm[0])) * (float(bbox_norm[3]) - float(bbox_norm[1])))
    cov_term = 0.0
    if cov > 0.0 and source_kind != "scanned_page":
        if 0.08 <= cov <= 0.70:
            cov_term = 0.3
        elif cov > 0.85:
            cov_term = -0.6
        elif cov < 0.03:
            cov_term = -0.5

    w_f = max(1.0, float(width))
    h_f = max(1.0, float(height))
    ar = max(w_f / h_f, h_f / w_f)
    if ar > 4.5:
        ar_term = -1.0
    elif ar <= 2.5:
        ar_term = 0.2
    else:
        ar_term = 0.0

    return round(base + res_term + cov_term + ar_term, 4)


def _select_visual_uids(candidates: list[dict[str, Any]], max_keep: int) -> set[str]:
    """2-pass cross-page diversity selector: Pass 1 picks best visual per page, Pass 2 fills remaining slots."""
    if max_keep <= 0 or len(candidates) <= max_keep:
        return {c["uid"] for c in candidates}

    def _rank_key(c: dict[str, Any]) -> tuple[float, int, int, int]:
        p_sort = int(c["page_num"]) if c.get("page_num") is not None else 10**9
        return (-float(c["score"]), p_sort, int(c["slot_idx"]), int(c["sub_idx"]))

    best_by_page: dict[Any, dict[str, Any]] = {}
    for cand in candidates:
        pkey = cand["page_num"] if cand.get("page_num") is not None else ("slot", cand["slot_idx"])
        cur = best_by_page.get(pkey)
        if cur is None or _rank_key(cand) < _rank_key(cur):
            best_by_page[pkey] = cand

    kept: set[str] = set()
    for cand in sorted(best_by_page.values(), key=_rank_key):
        if len(kept) >= max_keep:
            break
        kept.add(cand["uid"])

    if len(kept) < max_keep:
        for cand in sorted(candidates, key=_rank_key):
            if len(kept) >= max_keep:
                break
            if cand["uid"] not in kept:
                kept.add(cand["uid"])

    return kept


def _format_omitted_visual_placeholder(
    label: str,
    page_num: int | None,
    position_note: str,
    width: int,
    height: int,
    reason_text: str,
) -> str:
    prefix = f"第 {page_num} 页省略次要插图" if page_num is not None else "省略次要插图"
    meta_parts: list[str] = [f"`{label}`"]
    if position_note:
        meta_parts.append(position_note)
    if width > 0 and height > 0:
        meta_parts.append(f"{width}×{height}")
    return f"> [{prefix} {' · '.join(meta_parts)}（{reason_text}）]"


def _slice_text_cleanly(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    nl = cut.rfind("\n")
    if nl >= int(max_chars * 0.7):
        cut = cut[:nl]
    return cut.rstrip()


def _estimate_result_bytes(res: DocumentRouteResult) -> int:
    sz = len(res.markdown.encode("utf-8", errors="ignore")) + 1024
    sz += len(res.page_stats) * 128 + len(res.items) * 256
    seen_texts: set[int] = {id(res.markdown)}
    seen_urls: set[int] = set()
    for im in res.images_for_vlm:
        du = im.get("data_url")
        if isinstance(du, str) and id(du) not in seen_urls:
            seen_urls.add(id(du))
            sz += len(du)
    for blk in res.ordered_blocks:
        if blk.get("type") == "text":
            txt = blk.get("text")
            if isinstance(txt, str) and id(txt) not in seen_texts:
                seen_texts.add(id(txt))
                sz += len(txt.encode("utf-8", errors="ignore"))
        elif blk.get("type") == "image":
            du = blk.get("data_url")
            if isinstance(du, str) and id(du) not in seen_urls:
                seen_urls.add(id(du))
                sz += len(du)
    return sz


def _bbox_to_norm(bbox: list[int] | list[float], iw: int, ih: int) -> list[float]:
    w = max(1.0, float(iw))
    h = max(1.0, float(ih))
    return [
        round(max(0.0, min(1.0, float(bbox[0]) / w)), 3),
        round(max(0.0, min(1.0, float(bbox[1]) / h)), 3),
        round(max(0.0, min(1.0, float(bbox[2]) / w)), 3),
        round(max(0.0, min(1.0, float(bbox[3]) / h)), 3),
    ]


def _classify_layout_features(
    boxes: list[list[float]],
    class_names: list[str],
    scores: list[float],
    w: int,
    h: int,
) -> dict[str, Any]:
    area_tot = max(1.0, float(w * h))
    fig_area = 0.0
    txt_area = 0.0
    doc_title_cnt = 0
    table_cnt = 0
    formula_cnt = 0
    text_box_cnt = 0
    min_text_h_ratio = 1.0
    class_counts: dict[str, int] = {}

    for b, n in zip(boxes, class_names):
        nl = str(n).lower()
        class_counts[nl] = class_counts.get(nl, 0) + 1
        x1, y1, x2, y2 = b[:4]
        bw = max(0.0, x2 - x1)
        bh = max(0.0, y2 - y1)
        ba = bw * bh
        if nl in ("chart", "image", "figure", "figure_panel"):
            fig_area += ba
        elif nl in (
            "doc_title", "paragraph_title", "text", "abstract", "table",
            "display_formula", "inline_formula", "algorithm", "reference",
            "reference_content", "aside_text", "footnote", "vertical_text",
            "figure_title", "figure_caption", "table_caption",
        ):
            txt_area += ba
        if nl == "doc_title":
            doc_title_cnt += 1
        elif nl == "table":
            table_cnt += 1
        elif "formula" in nl:
            formula_cnt += 1
        elif nl in ("text", "paragraph_title", "abstract", "reference_content"):
            text_box_cnt += 1
            if bh > 4.0:
                min_text_h_ratio = min(min_text_h_ratio, bh / float(h))

    mean_conf = float(np.mean(scores)) if scores else 0.0
    return {
        "box_count": len(boxes),
        "mean_conf": round(mean_conf, 3),
        "figure_area_ratio": round(min(1.0, fig_area / area_tot), 3),
        "doc_text_area_ratio": round(min(1.0, txt_area / area_tot), 3),
        "doc_title_count": doc_title_cnt,
        "table_count": table_cnt,
        "formula_count": formula_cnt,
        "text_box_count": text_box_cnt,
        "min_text_h_ratio": round(min_text_h_ratio, 4),
        "class_counts": class_counts,
    }


def decide_tier2_route(
    q: ImageQualityMetrics,
    lf: dict[str, Any],
    merged_crop_count: int,
    batch_size: int,
    th: RouterThresholds,
) -> tuple[str, str]:
    """Calibrated Tier-2 decision rule on (ImageQualityMetrics, LayoutFeatures) -> (route, reason)."""
    # 1. Dark UI / IDE / Dashboard screenshot protection -> direct_vlm
    if (
        q.median_luma < th.dark_ui_max_luma
        and lf["doc_text_area_ratio"] < th.dark_ui_max_text_area
        and lf["table_count"] == 0
        and lf["doc_title_count"] == 0
    ):
        return "direct_vlm", "dark_ui_screenshot"

    # 2. Pure figure / photograph / low layout confidence -> direct_vlm
    if lf["figure_area_ratio"] >= th.pure_figure_min_area:
        return "direct_vlm", "figure_dominant"
    if lf["box_count"] <= 2 and lf["doc_text_area_ratio"] < 0.15:
        return "direct_vlm", "sparse_non_document"
    if lf["mean_conf"] < th.min_layout_mean_conf and lf["table_count"] == 0 and lf["doc_title_count"] == 0:
        return "direct_vlm", "low_layout_confidence"

    # 3. Multi-crop latency-inversion guard (uses pre-truncation merged cluster count!) -> direct_vlm
    if (
        merged_crop_count >= th.inversion_min_crops
        and lf["figure_area_ratio"] > th.inversion_min_fig_area
        and lf["doc_text_area_ratio"] < th.inversion_max_text_area
    ):
        return "direct_vlm", "multi_crop_inversion_guard"

    # 4. Pure technical diagram / chart / landscape slide -> direct_vlm
    if (
        lf["doc_text_area_ratio"] < th.diagram_max_text_area
        and lf["table_count"] == 0
        and lf["formula_count"] == 0
        and lf["doc_title_count"] == 0
        and (q.pixels < th.dense_doc_min_pixels or q.aspect_ratio >= th.diagram_landscape_ratio)
    ):
        return "direct_vlm", "diagram_or_slide"

    # 5. Degraded / skewed / shadowed / noisy document page -> dual-channel pipeline_ocr
    if q.needs_dual_channel and lf["doc_text_area_ratio"] >= th.degraded_min_text_area:
        return "pipeline_ocr", "degraded_photo_dual_channel"

    # 5b. High-res multi-figure academic page (2..max_crops_per_page stacked figures + captions):
    # Split captions to OCR and crop each figure separately at full resolution instead of starving all panels in 1x 1024-tok frame!
    if (
        q.pixels >= th.dense_doc_min_pixels
        and 2 <= merged_crop_count <= th.max_crops_per_page
        and lf["doc_text_area_ratio"] >= th.multi_fig_min_text_area
    ):
        return "pipeline_ocr", "multi_figure_academic_page"

    # 6. High-res dense document / blur-risk / table / formula -> pipeline_ocr
    if q.pixels >= th.dense_doc_min_pixels and (
        lf["doc_text_area_ratio"] >= th.dense_doc_min_text_area
        or lf["table_count"] >= 1
        or lf["formula_count"] >= 1
        or lf["doc_title_count"] >= 1
        or (lf["text_box_count"] >= th.dense_doc_min_text_boxes and lf["min_text_h_ratio"] < th.dense_doc_small_line_h_ratio)
    ):
        return "pipeline_ocr", "dense_document_or_table"

    # 7. Batch multi-page document threshold (save 60-85% CPU vision time on multi-page scans)
    if (
        batch_size >= th.batch_min_images
        and lf["doc_text_area_ratio"] >= th.batch_min_text_area
        and q.median_luma >= th.batch_min_luma
    ):
        return "pipeline_ocr", "batch_document_pages"

    # Default safe fallback for ambiguous medium images -> direct_vlm
    return "direct_vlm", "default_direct_safe"


class DocRouter:
    def __init__(self, cfg: DocRouterConfig, pool: OfflineEnginePool):
        self.cfg = cfg
        self.pool = pool
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[DocumentRouteResult, int]] = OrderedDict()
        self._cache_bytes: int = 0
        self._tl = threading.local()
        self._sve_lock = threading.Lock()
        self._sve_stat: tuple[int, int] | None = None
        self._sve_keys: frozenset[str] = frozenset()
        self._stats_lock = threading.Lock()
        self._stats: dict[str, int] = {
            "requests_total": 0,
            "cache_hits": 0,
            "native_extract": 0,
            "direct_vlm": 0,
            "pipeline_ocr": 0,
            "fallback_vlm": 0,
            "dual_channel_triggered": 0,
            "charts_cropped": 0,
            "tables_extracted": 0,
        }

    def clear_cache(self) -> int:
        with self._cache_lock:
            n = len(self._cache)
            self._cache.clear()
            self._cache_bytes = 0
            return n

    def get_stats(self) -> dict[str, Any]:
        with self._stats_lock:
            st = dict(self._stats)
        with self._cache_lock:
            st["result_cache_entries"] = len(self._cache)
            st["result_cache_bytes"] = self._cache_bytes
        st["loaded_engines"] = self.pool.loaded_engines()
        st["rss_mib"] = self.pool.rss_mib()
        return st

    def _inc(self, key: str, delta: int = 1, dry_run: bool = False) -> None:
        if dry_run:
            return
        with self._stats_lock:
            self._stats[key] = self._stats.get(key, 0) + delta

    def _is_in_strata_vision_cache(self, raw_bytes: bytes) -> bool:
        """Read-only peek into Strata v2.2.4 persistent .sve cache index.json, cached by (mtime_ns, size)."""
        idx_path = Path(self.cfg.strata_vision_cache_index)
        try:
            st = idx_path.stat()
        except OSError:
            return False

        sig = (st.st_mtime_ns, st.st_size)
        with self._sve_lock:
            if self._sve_stat != sig:
                try:
                    data = json.loads(idx_path.read_text(encoding="utf-8"))
                    entries = data.get("entries") or {}
                    self._sve_keys = frozenset(entries.keys()) if isinstance(entries, dict) else frozenset()
                    self._sve_stat = sig
                except Exception:
                    return False
            keys = self._sve_keys

        if not keys:
            return False
        digest = hashlib.sha256(raw_bytes).hexdigest()
        return digest in keys or digest[:16] in keys

    def _current_deadline(self, explicit: float | None = None) -> float | None:
        if explicit is not None:
            return explicit
        return getattr(self._tl, "deadline", None)

    def route_image(
        self,
        img_item: ExtractedImage,
        mode: str = "auto",
        prompt_text: str = "",
        batch_size: int = 1,
        dry_run: bool = False,
        deadline: float | None = None,
    ) -> RoutedImageResult:
        th = self.cfg.thresholds
        t_start = time.perf_counter()
        eff_mode = normalize_mode(mode, prompt_text)
        eff_deadline = self._current_deadline(deadline)
        _check_deadline(eff_deadline, "before_route_image")

        # Tier 1: Zero-model fast-path (<5 ms)
        if eff_mode == "direct":
            self._inc("direct_vlm", dry_run=dry_run)
            return RoutedImageResult(
                label=img_item.label,
                route="direct_vlm",
                reason="explicit_direct_mode",
                keep_original_image=True,
                features={"width": img_item.width, "height": img_item.height, "pixels": img_item.width * img_item.height},
                timings_ms={"total": round((time.perf_counter() - t_start) * 1000.0, 1)},
            )

        pixels = img_item.width * img_item.height
        max_side = max(img_item.width, img_item.height)
        min_side = min(img_item.width, img_item.height)
        if eff_mode == "auto":
            if (pixels <= th.small_image_max_pixels and max_side <= th.small_image_max_side) or min_side < th.tiny_min_side:
                self._inc("direct_vlm", dry_run=dry_run)
                return RoutedImageResult(
                    label=img_item.label,
                    route="direct_vlm",
                    reason="tier1_small_crisp_image",
                    keep_original_image=True,
                    features={"width": img_item.width, "height": img_item.height, "pixels": pixels},
                    timings_ms={"total": round((time.perf_counter() - t_start) * 1000.0, 1)},
                )
            if not img_item.is_scanned_page and self._is_in_strata_vision_cache(img_item.data):
                self._inc("direct_vlm", dry_run=dry_run)
                return RoutedImageResult(
                    label=img_item.label,
                    route="direct_vlm",
                    reason="tier1_strata_sve_cache_hit",
                    keep_original_image=True,
                    features={"width": img_item.width, "height": img_item.height, "pixels": pixels},
                    timings_ms={"total": round((time.perf_counter() - t_start) * 1000.0, 1)},
                )

        img_bgr = decode_image_to_bgr_safe(img_item.data)
        if img_bgr is None:
            raise ValueError(f"Failed to decode image {img_item.label}")

        t_q0 = time.perf_counter()
        q = measure_image_quality(img_bgr, th)
        q_ms = round((time.perf_counter() - t_q0) * 1000.0, 1)

        t_align0 = time.perf_counter()
        color_bgr = align_color_image(img_bgr, q, th)
        align_ms = round((time.perf_counter() - t_align0) * 1000.0, 1)

        boxes, names, scores, lay_ms = _call_pool_with_deadline(
            self.pool.run_layout, color_bgr, deadline=eff_deadline
        )
        ih, iw = color_bgr.shape[:2]
        lf = _classify_layout_features(boxes, names, scores, iw, ih)
        merged_figs = merge_figure_and_caption_boxes(boxes, names, iw, ih, th)

        if eff_mode == "pipeline":
            decision, reason = "pipeline_ocr", "explicit_pipeline_mode"
        else:
            decision, reason = decide_tier2_route(q, lf, len(merged_figs), batch_size, th)

        features = {
            **asdict(q),
            **lf,
            "merged_figure_crops": len(merged_figs),
            "batch_size": batch_size,
        }

        if dry_run or decision == "direct_vlm":
            if decision == "direct_vlm":
                self._inc("direct_vlm", dry_run=dry_run)
            return RoutedImageResult(
                label=img_item.label,
                route=decision,
                reason=reason,
                keep_original_image=(decision == "direct_vlm"),
                features=features,
                timings_ms={
                    "quality": q_ms,
                    "align": align_ms,
                    "layout": lay_ms,
                    "total": round((time.perf_counter() - t_start) * 1000.0, 1),
                },
            )

        _check_deadline(eff_deadline, "before_ocr_channel")
        t_ocr_pre0 = time.perf_counter()
        ocr_bgr = build_ocr_channel(color_bgr, q, th)
        ocr_pre_ms = round((time.perf_counter() - t_ocr_pre0) * 1000.0, 1)
        if q.needs_dual_channel:
            self._inc("dual_channel_triggered")

        kept_figs = list(merged_figs[: th.max_crops_per_page])
        dropped_page_figs = list(merged_figs[th.max_crops_per_page :])

        # Mask pure figure regions for BOTH kept and page-omitted figures so axis ticks don't pollute OCR text.
        ocr_input = ocr_bgr.copy()
        for fig in kept_figs + dropped_page_figs:
            for pbox in fig.get("pure_fig_boxes") or [fig["box"]]:
                fx1, fy1, fx2, fy2 = [int(v) for v in pbox]
                cv2.rectangle(ocr_input, (max(0, fx1), max(0, fy1)), (min(iw, fx2), min(ih, fy2)), (255, 255, 255), thickness=-1)

        ocr_boxes, ocr_txts, ocr_scores, ocr_ms = _call_pool_with_deadline(
            self.pool.run_ocr, ocr_input, deadline=eff_deadline
        )
        ocr_items: list[tuple[tuple[float, float, float, float], str, float]] = [
            (_box_xyxy(ob), txt, sc) for ob, txt, sc in zip(ocr_boxes, ocr_txts, ocr_scores)
        ]

        crops = crop_clean_charts_from_color(color_bgr, kept_figs, img_item.label, th)
        for cobj in crops:
            cobj["bbox_norm"] = _bbox_to_norm(cobj["bbox"], iw, ih)
            cobj["position_note"] = format_spatial_position(cobj["bbox_norm"], img_item.position_note or "页内")
        if crops:
            self._inc("charts_cropped", len(crops))

        dropped_crop_objs: list[dict[str, Any]] = []
        for d_idx, dfig in enumerate(sorted(dropped_page_figs, key=lambda m: (m["box"][1], m["box"][0])), 1):
            dx1, dy1, dx2, dy2 = [int(round(v)) for v in dfig["box"]]
            dbnorm = _bbox_to_norm([dx1, dy1, dx2, dy2], iw, ih)
            dropped_crop_objs.append({
                "id": f"{img_item.label}#omitted_fig{d_idx}",
                "bbox": [dx1, dy1, dx2, dy2],
                "bbox_norm": dbnorm,
                "position_note": format_spatial_position(dbnorm, img_item.position_note or "页内"),
                "width": max(1, dx2 - dx1),
                "height": max(1, dy2 - dy1),
            })

        used_ocr = [False] * len(ocr_items)
        table_ms_total = 0.0
        extra_fallback_crops: list[dict[str, Any]] = []
        table_fallbacks_emitted = 0
        md_blocks: list[str] = []
        flow_blocks: list[dict[str, Any]] = []
        fig_emitted: set[int] = set()
        dropped_fig_emitted: set[int] = set()

        def _append_text(t: str) -> None:
            md_blocks.append(t)
            flow_blocks.append({"type": "text", "text": t})

        def _append_inline_crop(cobj: dict[str, Any], source: str, desc_prefix: str) -> None:
            pos = cobj.get("position_note") or format_spatial_position(cobj.get("bbox_norm"), "页内")
            tag = f"> [{desc_prefix} `{cobj['id']}` · {pos} · {cobj['width']}×{cobj['height']}]"
            md_blocks.append(tag)
            # Keep anchor tag bound atomically to the image block so Stream-2 omission leaves zero dangling anchors.
            flow_blocks.append({
                "type": "image",
                "id": cobj["id"],
                "source": source,
                "bbox_norm": cobj.get("bbox_norm"),
                "position_note": pos,
                "width": cobj["width"],
                "height": cobj["height"],
                "labels": cobj.get("labels", []),
                "data_url": cobj["data_url"],
                "page_num": img_item.page_num,
                "_anchor_tag": tag,
            })

        def _append_dropped_page_fig(dobj: dict[str, Any]) -> None:
            tag = _format_omitted_visual_placeholder(
                dobj["id"],
                img_item.page_num,
                dobj["position_note"],
                dobj["width"],
                dobj["height"],
                f"超出单页裁片上限 {th.max_crops_per_page} 张",
            )
            _append_text(tag)

        for b_idx, (lbox, lname) in enumerate(zip(boxes, names)):
            nl = str(lname).lower()
            lxy = (lbox[0], lbox[1], lbox[2], lbox[3])

            if nl in ("chart", "image", "figure", "figure_panel"):
                for ci, cobj in enumerate(crops):
                    if ci in fig_emitted:
                        continue
                    if _ioa_box_in_region(lxy, tuple(cobj["bbox"])) >= 0.35:
                        fig_emitted.add(ci)
                        _append_inline_crop(cobj, "chart_crop", "原位图表裁片")
                for di, dobj in enumerate(dropped_crop_objs):
                    if di in dropped_fig_emitted:
                        continue
                    if _ioa_box_in_region(lxy, tuple(dobj["bbox"])) >= 0.35:
                        dropped_fig_emitted.add(di)
                        _append_dropped_page_fig(dobj)
                continue

            if nl in ("header", "footer", "page_number", "header_image", "footer_image"):
                for oi, (oxy, _, _) in enumerate(ocr_items):
                    if not used_ocr[oi] and _ioa_box_in_region(oxy, lxy) >= 0.5:
                        used_ocr[oi] = True
                continue

            matched: list[tuple[tuple[float, float, float, float], str, float]] = []
            for oi, (oxy, otxt, osc) in enumerate(ocr_items):
                if used_ocr[oi]:
                    continue
                if _ioa_box_in_region(oxy, lxy) >= 0.45:
                    used_ocr[oi] = True
                    matched.append((oxy, otxt, osc))

            if nl == "table":
                tx1, ty1 = max(0, int(lbox[0]) - 6), max(0, int(lbox[1]) - 6)
                tx2, ty2 = min(iw, int(lbox[2]) + 6), min(ih, int(lbox[3]) + 6)
                tcrop_ocr = ocr_bgr[ty1:ty2, tx1:tx2]
                rel_items = [
                    ((oxy[0] - tx1, oxy[1] - ty1, oxy[2] - tx1, oxy[3] - ty1), otxt, osc)
                    for oxy, otxt, osc in matched
                ]

                # On degraded/skewed dense tables (e.g. borderless 3-line academic tables), skip SLANetPlus
                # pipe alignment (which can drift rows and mislead the VLM) and emit clean deskewed RGB table crop
                # directly in-place alongside raw assistive OCR lines!
                skip_slanet_for_degraded = q.needs_dual_channel and len(matched) >= th.degraded_table_attach_min_lines
                tbl_md: str | None = None
                tms = 0.0
                if not skip_slanet_for_degraded and tcrop_ocr.size > 0:
                    try:
                        tbl_md, tms = _call_pool_with_deadline(
                            self.pool.run_table_markdown, tcrop_ocr, rel_items, deadline=eff_deadline
                        )
                    except DocBudgetExceededError:
                        # OCR already succeeded for this page: degrade gracefully to raw OCR + table_fallback crop.
                        tbl_md, tms = None, 0.0
                    except Exception:
                        tbl_md, tms = None, 0.0
                table_ms_total += tms

                if tbl_md:
                    self._inc("tables_extracted")
                    _append_text(tbl_md)
                else:
                    tcrop_color = color_bgr[ty1:ty2, tx1:tx2]
                    if tcrop_color.size > 0 and table_fallbacks_emitted < 2:
                        tcrop_color = resize_crop_if_needed(tcrop_color, th.max_crop_dim)
                        ok, buf = cv2.imencode(".png", tcrop_color)
                        if ok:
                            bnorm = _bbox_to_norm([tx1, ty1, tx2, ty2], iw, ih)
                            fb_obj = {
                                "id": f"{img_item.label}#table_fallback_{b_idx}",
                                "labels": ["table_fallback"],
                                "bbox": [tx1, ty1, tx2, ty2],
                                "bbox_norm": bnorm,
                                "position_note": format_spatial_position(bnorm, img_item.position_note or "页内"),
                                "width": int(tcrop_color.shape[1]),
                                "height": int(tcrop_color.shape[0]),
                                "data_url": f"data:image/png;base64,{base64.b64encode(buf.tobytes()).decode('ascii')}",
                            }
                            extra_fallback_crops.append(fb_obj)
                            table_fallbacks_emitted += 1
                            _append_inline_crop(
                                fb_obj,
                                "table_fallback",
                                "原位表格原图（请以表格原图行列对齐为准）",
                            )
                    matched.sort(key=lambda x: (round(x[0][1] / 12.0), x[0][0]))
                    raw_lines = "\n".join(x[1] for x in matched)
                    if raw_lines:
                        _append_text(f"```text\n{raw_lines}\n```")
                continue

            if not matched:
                continue
            matched.sort(key=lambda x: (round(x[0][1] / 12.0), x[0][0]))
            joined = " ".join(x[1].strip() for x in matched if x[1].strip())
            if not joined:
                continue
            if nl == "doc_title":
                _append_text(f"# {joined}")
            elif nl == "paragraph_title":
                _append_text(f"## {joined}")
            elif "formula" in nl:
                _append_text(f"$$\n{joined}\n$$")
            elif nl in ("figure_title", "figure_caption", "table_caption"):
                _append_text(f"*{joined}*")
            else:
                _append_text(joined)

        leftovers = [ocr_items[i] for i in range(len(ocr_items)) if not used_ocr[i]]
        if leftovers:
            leftovers.sort(key=lambda x: (round(x[0][1] / 14.0), x[0][0]))
            left_txt = "\n".join(x[1].strip() for x in leftovers if x[1].strip())
            if left_txt:
                _append_text(left_txt)

        for ci, cobj in enumerate(crops):
            if ci not in fig_emitted:
                _append_inline_crop(cobj, "chart_crop", "原位图表裁片")
        for di, dobj in enumerate(dropped_crop_objs):
            if di not in dropped_fig_emitted:
                _append_dropped_page_fig(dobj)

        all_crops = crops + extra_fallback_crops
        md_text = "\n\n".join(md_blocks).strip()
        ocr_chars = sum(len("".join(str(t).split())) for t in ocr_txts)
        ocr_mean_conf = round(float(np.mean(ocr_scores)), 3) if ocr_scores else 0.0
        features["ocr_lines"] = len(ocr_txts)
        features["ocr_chars"] = ocr_chars
        features["ocr_mean_conf"] = ocr_mean_conf
        features["omitted_page_crops"] = len(dropped_crop_objs)

        timings = {
            "quality": q_ms,
            "preprocess": round(align_ms + ocr_pre_ms, 1),
            "layout": lay_ms,
            "ocr": ocr_ms,
            "table": round(table_ms_total, 1),
            "total": round((time.perf_counter() - t_start) * 1000.0, 1),
        }

        has_doc_text_or_table = lf["doc_text_area_ratio"] >= th.degraded_min_text_area or lf["table_count"] >= 1
        fallback_reason = None
        if ocr_scores and ocr_mean_conf < th.fallback_min_ocr_conf:
            fallback_reason = f"tier3_low_ocr_conf({ocr_mean_conf:.2f}<{th.fallback_min_ocr_conf})"
        elif not ocr_scores and has_doc_text_or_table:
            fallback_reason = "tier3_empty_ocr_on_doc"
        elif has_doc_text_or_table and ocr_chars < th.fallback_min_chars_for_dense:
            fallback_reason = f"tier3_sparse_ocr_on_doc(chars={ocr_chars})"

        if fallback_reason:
            self._inc("fallback_vlm")
            note = f"> [低置信度回退原图：{fallback_reason}，已保留原图供多模态模型直接复核]\n\n"
            return RoutedImageResult(
                label=img_item.label,
                route="fallback_vlm",
                reason=fallback_reason,
                markdown=(note + md_text).strip(),
                crops=[],
                ordered_blocks=[],
                atomic_blocks=[],
                keep_original_image=True,
                features=features,
                timings_ms=timings,
            )

        self._inc("pipeline_ocr")
        hdr = f"### {img_item.label}（离线版面解构 · {'双通道纠偏去噪' if q.needs_dual_channel else '标准通道'} · OCR均信 {ocr_mean_conf:.2f}）"
        page_flow = [{"type": "text", "text": hdr}] + flow_blocks
        return RoutedImageResult(
            label=img_item.label,
            route="pipeline_ocr",
            reason=reason,
            markdown=f"{hdr}\n\n{md_text}",
            crops=all_crops,
            ordered_blocks=_expand_atomic_blocks(page_flow),
            atomic_blocks=page_flow,
            keep_original_image=False,
            omitted_crops=len(dropped_crop_objs),
            features=features,
            timings_ms=timings,
        )

    def route_document(
        self,
        data: bytes,
        filename: str,
        mime: str = "",
        mode: str = "auto",
        prompt_text: str = "",
        batch_hint: int = 1,
        dry_run: bool = False,
        deadline_mono: float | None = None,
    ) -> DocumentRouteResult:
        self._inc("requests_total", dry_run=dry_run)
        t0 = time.perf_counter()

        th = self.cfg.thresholds
        eff_mode = normalize_mode(mode, prompt_text)
        ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        mime_main = (mime or "").lower().split(";")[0].strip()
        batch_bucket = "batch" if batch_hint >= th.batch_min_images else "single"
        th_payload = json.dumps(
            {"th": dict(th.__dict__), "text_max_chars": self.cfg.text_max_chars},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        th_sig = hashlib.blake2b(th_payload, digest_size=6).hexdigest()
        fn_sig = hashlib.blake2b(filename.encode("utf-8", errors="ignore"), digest_size=6).hexdigest()
        cache_key = (
            f"{hashlib.sha256(data).hexdigest()}:{ext}:{mime_main}:fn{fn_sig}:{eff_mode}:{batch_bucket}:"
            f"{self.cfg.pdf_backend}:{self.cfg.engine_backend}:{self.cfg.ocr_version}:"
            f"cls{int(self.cfg.ocr_use_cls)}:th{th_sig}"
        )

        use_cache = (not dry_run) and self.cfg.result_cache_size > 0 and self.cfg.result_cache_max_bytes > 0
        if use_cache:
            with self._cache_lock:
                entry = self._cache.get(cache_key)
                if entry is not None:
                    hit, _sz = entry
                    self._cache.move_to_end(cache_key)
                    self._inc("cache_hits")
                    return DocumentRouteResult(
                        filename=filename,
                        file_kind=hit.file_kind,
                        primary_route=hit.primary_route,
                        markdown=hit.markdown,
                        images_for_vlm=list(hit.images_for_vlm),
                        ordered_blocks=list(hit.ordered_blocks),
                        items=list(hit.items),
                        page_stats=list(hit.page_stats),
                        warnings=list(hit.warnings),
                        budget_summary=dict(hit.budget_summary),
                        total_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        cache_hit=True,
                    )

        doc_wall_s = float(getattr(th, "doc_max_wall_s", 60.0) or 0.0)
        parse_wall_s = float(getattr(th, "pdf_max_parse_s", 20.0) or 0.0)
        max_text_chars = int(getattr(th, "pdf_max_text_chars", 120_000) or 0)
        max_vlm_images = int(getattr(th, "pdf_max_vlm_images", 16) or 0)
        pre_route_embed_cap = max(max_vlm_images * 2, 32) if max_vlm_images > 0 else 0

        now_mono = time.monotonic()
        doc_deadline: float | None = (now_mono + doc_wall_s) if doc_wall_s > 0.0 else None
        if deadline_mono is not None:
            doc_deadline = min(doc_deadline, deadline_mono) if doc_deadline is not None else deadline_mono

        if parse_wall_s > 0.0:
            parse_cand = now_mono + parse_wall_s
            parse_deadline: float | None = min(doc_deadline, parse_cand) if doc_deadline is not None else parse_cand
        else:
            parse_deadline = doc_deadline

        prev_deadline = getattr(self._tl, "deadline", None)
        self._tl.deadline = doc_deadline
        try:
            native = _call_parse_native_with_deadline(data, filename, mime, self.cfg, parse_deadline)
            if native.markdown_sections:
                self._inc("native_extract", dry_run=dry_run)

            parse_meta = dict(getattr(native, "parse_meta", None) or {})
            wall_timeout_hit = bool(parse_meta.get("wall_timeout_hit", False)) or (
                parse_meta.get("stop_reason") in ("wall_timeout", "pdf_max_parse_s")
            )

            flow = native.content_flow or (
                [{"type": "text", "text": s} for s in native.markdown_sections]
                + [{"type": "image_ref", "index": i} for i in range(len(native.images_to_route))]
            )

            cum_text_chars = int(parse_meta.get("emitted_md_chars", 0) or 0)
            if cum_text_chars <= 0:
                cum_text_chars = sum(len(str(n.get("text") or "")) for n in flow if n.get("type") == "text")

            total_pages_meta = parse_meta.get("total_pages")
            if total_pages_meta is None and native.file_kind == "pdf":
                pnums = [ps.get("page") for ps in native.page_stats if isinstance(ps.get("page"), int)]
                total_pages_meta = max(pnums) if pnums else None

            # Partition image slots: parser-evicted vs scanned pages vs embedded figures vs standalone image
            parser_omitted: dict[int, str] = {}
            scan_indices: list[int] = []
            embed_indices: list[int] = []
            for idx, im_item in enumerate(native.images_to_route):
                om_reason = getattr(im_item, "omitted_reason", None)
                if om_reason or not im_item.data:
                    parser_omitted[idx] = str(om_reason or "candidate_pool_evicted")
                elif im_item.is_scanned_page:
                    scan_indices.append(idx)
                elif native.file_kind != "image":
                    embed_indices.append(idx)

            # Cheap geometry-based pre-filter for extreme embedded-image counts (avoids burning layout CPU on 100+ figures)
            pre_pruned: dict[int, str] = {}
            if (
                native.file_kind != "image"
                and pre_route_embed_cap > 0
                and len(embed_indices) > pre_route_embed_cap
            ):
                pre_cands: list[dict[str, Any]] = []
                for idx in embed_indices:
                    im_item = native.images_to_route[idx]
                    skind = str(getattr(im_item, "source_kind", "embedded_image") or "embedded_image")
                    sc = _score_visual_candidate(
                        source="direct_vlm",
                        source_kind=skind,
                        labels=[],
                        width=im_item.width,
                        height=im_item.height,
                        bbox_norm=im_item.bbox_norm,
                        page_area_ratio=float(getattr(im_item, "page_area_ratio", 0.0) or 0.0),
                    )
                    pre_cands.append({
                        "uid": str(idx),
                        "slot_idx": idx,
                        "sub_idx": 0,
                        "page_num": im_item.page_num,
                        "score": sc,
                    })
                kept_pre = _select_visual_uids(pre_cands, pre_route_embed_cap)
                for idx in embed_indices:
                    if str(idx) not in kept_pre:
                        pre_pruned[idx] = "pre_route_visual_budget"

            # Fix batch_size semantics: only scanned pages trigger multi-page scan batch OCR rule!
            scan_batch = max(batch_hint, len(scan_indices))

            routed_by_idx: dict[int, RoutedImageResult] = {}
            items_meta: list[dict[str, Any]] = []
            budget_skipped: dict[int, str] = {}
            ocr_omitted_pages: list[int] = []
            ocr_stop_reason: str | None = None
            ocr_pages_routed = 0
            page_level_omitted_crops = 0

            # Stream 1: route scanned pages + selected embedded images under shared text-char & wall-clock budgets
            for idx, im_item in enumerate(native.images_to_route):
                if idx in parser_omitted:
                    items_meta.append({
                        "label": im_item.label,
                        "route": "omitted_visual",
                        "reason": parser_omitted[idx],
                        "keep_original_image": False,
                        "crops": 0,
                        "features": {"width": im_item.width, "height": im_item.height},
                        "timings_ms": {},
                    })
                    continue
                if idx in pre_pruned:
                    items_meta.append({
                        "label": im_item.label,
                        "route": "omitted_visual",
                        "reason": pre_pruned[idx],
                        "keep_original_image": False,
                        "crops": 0,
                        "features": {"width": im_item.width, "height": im_item.height},
                        "timings_ms": {},
                    })
                    continue

                if im_item.is_scanned_page:
                    if ocr_stop_reason is not None:
                        budget_skipped[idx] = ocr_stop_reason
                        if im_item.page_num is not None:
                            ocr_omitted_pages.append(int(im_item.page_num))
                        continue
                    if (
                        native.file_kind == "pdf"
                        and max_text_chars > 0
                        and cum_text_chars >= max_text_chars
                    ):
                        ocr_stop_reason = "text_char_budget"
                        budget_skipped[idx] = ocr_stop_reason
                        if im_item.page_num is not None:
                            ocr_omitted_pages.append(int(im_item.page_num))
                        continue
                    if doc_deadline is not None and time.monotonic() >= doc_deadline:
                        ocr_stop_reason = "wall_timeout"
                        wall_timeout_hit = True
                        budget_skipped[idx] = ocr_stop_reason
                        if im_item.page_num is not None:
                            ocr_omitted_pages.append(int(im_item.page_num))
                        continue
                else:
                    if doc_deadline is not None and time.monotonic() >= doc_deadline:
                        wall_timeout_hit = True
                        budget_skipped[idx] = "wall_timeout"
                        continue

                item_batch = scan_batch if im_item.is_scanned_page else batch_hint
                try:
                    # Keep 5-arg call signature compatible with subclasses like _BarrierRouter (deadline via self._tl).
                    rr = self.route_image(
                        im_item,
                        mode=eff_mode,
                        prompt_text=prompt_text,
                        batch_size=item_batch,
                        dry_run=dry_run,
                    )
                except DocBudgetExceededError:
                    wall_timeout_hit = True
                    budget_skipped[idx] = "wall_timeout"
                    if im_item.is_scanned_page:
                        ocr_stop_reason = "wall_timeout"
                        if im_item.page_num is not None:
                            ocr_omitted_pages.append(int(im_item.page_num))
                    continue

                if im_item.is_scanned_page:
                    ocr_pages_routed += 1
                page_level_omitted_crops += int(getattr(rr, "omitted_crops", 0) or 0)

                # Enforce shared text-char budget across scanned OCR text as well (solo page-1 overflow sliced cleanly)
                if native.file_kind == "pdf" and max_text_chars > 0 and rr.markdown:
                    rem_chars = max_text_chars - cum_text_chars
                    if cum_text_chars == 0 and len(rr.markdown) > max_text_chars:
                        rr.markdown = _slice_text_cleanly(rr.markdown, max_text_chars)
                        if rr.atomic_blocks:
                            budget_left = max_text_chars
                            clipped_blocks: list[dict[str, Any]] = []
                            for blk in rr.atomic_blocks:
                                if blk.get("type") == "text":
                                    t = str(blk.get("text") or "")
                                    if budget_left <= 0:
                                        continue
                                    if len(t) > budget_left:
                                        t = _slice_text_cleanly(t, budget_left)
                                        budget_left = 0
                                    else:
                                        budget_left -= len(t)
                                    if t:
                                        clipped_blocks.append({"type": "text", "text": t})
                                else:
                                    clipped_blocks.append(blk)
                            rr.atomic_blocks = clipped_blocks
                            rr.ordered_blocks = _expand_atomic_blocks(clipped_blocks)
                        cum_text_chars = max_text_chars
                        if im_item.is_scanned_page:
                            ocr_stop_reason = "text_char_budget"
                    else:
                        cum_text_chars += len(rr.markdown)
                        if im_item.is_scanned_page and rem_chars <= 0:
                            ocr_stop_reason = "text_char_budget"

                routed_by_idx[idx] = rr
                items_meta.append({
                    "label": rr.label,
                    "route": rr.route,
                    "reason": rr.reason,
                    "keep_original_image": rr.keep_original_image,
                    "crops": len(rr.crops),
                    "features": rr.features,
                    "timings_ms": rr.timings_ms,
                })
        finally:
            self._tl.deadline = prev_deadline

        # Stream 2: Document-wide 2-pass visual priority selector (PDF + DOCX/XLSX/PPTX; standalone image exempt)
        visual_candidates: list[dict[str, Any]] = []
        if not dry_run:
            for idx in sorted(routed_by_idx.keys()):
                im_item = native.images_to_route[idx]
                rr = routed_by_idx[idx]
                if rr.keep_original_image:
                    skind = str(
                        getattr(
                            im_item,
                            "source_kind",
                            "scanned_page" if im_item.is_scanned_page else "embedded_image",
                        )
                        or "embedded_image"
                    )
                    visual_candidates.append({
                        "uid": f"slot{idx}:orig",
                        "slot_idx": idx,
                        "sub_idx": 0,
                        "page_num": im_item.page_num,
                        "score": _score_visual_candidate(
                            source=rr.route,
                            source_kind=skind,
                            labels=[],
                            width=im_item.width,
                            height=im_item.height,
                            bbox_norm=im_item.bbox_norm,
                            page_area_ratio=float(getattr(im_item, "page_area_ratio", 0.0) or 0.0),
                        ),
                    })
                else:
                    blocks_src = rr.atomic_blocks if rr.atomic_blocks else rr.ordered_blocks
                    sub_i = 0
                    for blk in blocks_src:
                        if blk.get("type") != "image":
                            continue
                        src = str(blk.get("source") or "chart_crop")
                        visual_candidates.append({
                            "uid": f"slot{idx}:crop{sub_i}",
                            "slot_idx": idx,
                            "sub_idx": sub_i,
                            "page_num": im_item.page_num,
                            "score": _score_visual_candidate(
                                source=src,
                                source_kind=src,
                                labels=list(blk.get("labels") or []),
                                width=int(blk.get("width") or 0),
                                height=int(blk.get("height") or 0),
                                bbox_norm=blk.get("bbox_norm"),
                            ),
                        })
                        sub_i += 1

        if (
            dry_run
            or native.file_kind == "image"
            or max_vlm_images <= 0
            or len(visual_candidates) <= max_vlm_images
        ):
            kept_uids = {c["uid"] for c in visual_candidates}
        else:
            kept_uids = _select_visual_uids(visual_candidates, max_vlm_images)

        stream2_omitted_count = len(visual_candidates) - len(kept_uids)
        parser_evicted_count = int(parse_meta.get("candidate_images_evicted", 0) or 0)
        if parser_evicted_count < len(parser_omitted):
            parser_evicted_count = len(parser_omitted)
        pre_pruned_count = len(pre_pruned)
        embed_timeout_omitted = sum(
            1 for idx, rsn in budget_skipped.items() if rsn == "wall_timeout" and not native.images_to_route[idx].is_scanned_page
        )
        total_visuals_omitted = (
            stream2_omitted_count
            + pre_pruned_count
            + parser_evicted_count
            + page_level_omitted_crops
            + embed_timeout_omitted
        )
        total_visuals_detected = len(kept_uids) + total_visuals_omitted

        # Single-Source Original-Position Splicer: build ordered_blocks, images_for_vlm & markdown strictly from flow
        raw_ordered: list[dict[str, Any]] = []
        vlm_images: list[dict[str, Any]] = []
        if not dry_run:
            pending_skipped_scans: list[tuple[int | None, str]] = []

            def _flush_skipped_scans() -> None:
                if not pending_skipped_scans:
                    return
                pnums = [p for p, _ in pending_skipped_scans if p is not None]
                reason_code = pending_skipped_scans[0][1]
                reason_desc = (
                    f"触及单文档总耗时上限（{doc_wall_s:g} 秒）"
                    if reason_code == "wall_timeout"
                    else f"累计文本触及单次字符预算上限（{max_text_chars:,} 字符）"
                )
                if pnums:
                    rng = _format_page_ranges(pnums)
                    raw_ordered.append({
                        "type": "text",
                        "text": f"> [省略扫描/图像页：{rng}（共 {len(pnums)} 页），因{reason_desc}未读入]",
                    })
                else:
                    raw_ordered.append({
                        "type": "text",
                        "text": f"> [省略 {len(pending_skipped_scans)} 个扫描/图像页，因{reason_desc}未读入]",
                    })
                pending_skipped_scans.clear()

            for node in flow:
                ntype = node.get("type")
                if ntype == "text":
                    _flush_skipped_scans()
                    txt = str(node.get("text") or "")
                    if txt:
                        raw_ordered.append({"type": "text", "text": txt})
                elif ntype == "image_ref":
                    i_idx = int(node["index"])
                    im_item = native.images_to_route[i_idx]

                    if i_idx in budget_skipped and im_item.is_scanned_page:
                        pending_skipped_scans.append((im_item.page_num, budget_skipped[i_idx]))
                        continue

                    _flush_skipped_scans()

                    if i_idx in parser_omitted:
                        raw_ordered.append({
                            "type": "text",
                            "text": _format_omitted_visual_placeholder(
                                im_item.label,
                                im_item.page_num,
                                im_item.position_note,
                                im_item.width,
                                im_item.height,
                                "超出候选图池上限，优先保留高价值图表",
                            ),
                        })
                        continue

                    if i_idx in pre_pruned:
                        raw_ordered.append({
                            "type": "text",
                            "text": _format_omitted_visual_placeholder(
                                im_item.label,
                                im_item.page_num,
                                im_item.position_note,
                                im_item.width,
                                im_item.height,
                                f"超出单文档视觉上限 {max_vlm_images} 张，优先保留高价值图表",
                            ),
                        })
                        continue

                    if i_idx in budget_skipped:
                        raw_ordered.append({
                            "type": "text",
                            "text": _format_omitted_visual_placeholder(
                                im_item.label,
                                im_item.page_num,
                                im_item.position_note,
                                im_item.width,
                                im_item.height,
                                f"触及单文档总耗时上限（{doc_wall_s:g} 秒）",
                            ),
                        })
                        continue

                    rr = routed_by_idx.get(i_idx)
                    if rr is None:
                        continue

                    if rr.keep_original_image:
                        uid = f"slot{i_idx}:orig"
                        if uid in kept_uids:
                            if im_item.position_note:
                                raw_ordered.append({
                                    "type": "text",
                                    "text": f"> [原位插图 `{im_item.label}` · {im_item.position_note} · {im_item.width}×{im_item.height}]",
                                })
                            if rr.markdown:
                                raw_ordered.append({"type": "text", "text": rr.markdown})
                            raw_ordered.append({
                                "type": "image",
                                "id": im_item.label,
                                "source": rr.route,
                                "bbox_norm": im_item.bbox_norm,
                                "position_note": im_item.position_note,
                                "width": im_item.width,
                                "height": im_item.height,
                                "data_url": _encode_image_data_url(im_item.data, im_item.mime),
                            })
                        else:
                            if rr.markdown:
                                raw_ordered.append({"type": "text", "text": rr.markdown})
                            raw_ordered.append({
                                "type": "text",
                                "text": _format_omitted_visual_placeholder(
                                    im_item.label,
                                    im_item.page_num,
                                    im_item.position_note,
                                    im_item.width,
                                    im_item.height,
                                    f"超出单文档视觉上限 {max_vlm_images} 张，优先保留高价值图表",
                                ),
                            })
                    elif rr.atomic_blocks or rr.ordered_blocks:
                        blocks_src = rr.atomic_blocks if rr.atomic_blocks else rr.ordered_blocks
                        sub_i = 0
                        for blk in blocks_src:
                            if blk.get("type") == "text":
                                txt = str(blk.get("text") or "")
                                if txt:
                                    raw_ordered.append({"type": "text", "text": txt})
                            elif blk.get("type") == "image":
                                uid = f"slot{i_idx}:crop{sub_i}"
                                sub_i += 1
                                if uid in kept_uids:
                                    anchor = blk.get("_anchor_tag")
                                    if anchor:
                                        raw_ordered.append({"type": "text", "text": str(anchor)})
                                    clean_img = {
                                        k: v for k, v in blk.items() if not k.startswith("_") and k != "page_num"
                                    }
                                    raw_ordered.append(clean_img)
                                else:
                                    raw_ordered.append({
                                        "type": "text",
                                        "text": _format_omitted_visual_placeholder(
                                            str(blk.get("id") or im_item.label),
                                            im_item.page_num,
                                            str(blk.get("position_note") or ""),
                                            int(blk.get("width") or 0),
                                            int(blk.get("height") or 0),
                                            f"超出单文档视觉上限 {max_vlm_images} 张，优先保留高价值图表",
                                        ),
                                    })
                    elif rr.markdown:
                        raw_ordered.append({"type": "text", "text": rr.markdown})

            _flush_skipped_scans()

        ordered_blocks = _merge_adjacent_text_blocks(raw_ordered)
        if not dry_run:
            vlm_images = [
                {k: v for k, v in blk.items() if k != "type"}
                for blk in ordered_blocks
                if blk.get("type") == "image"
            ]
            res_markdown = "\n\n".join(
                blk["text"] for blk in ordered_blocks if blk.get("type") == "text" and blk.get("text")
            ).strip()
        else:
            res_markdown = "\n\n---\n\n".join(p for p in native.markdown_sections if p).strip()

        # Reconcile warnings cleanly (single unified missing-page warning + single visual-budget warning)
        final_warnings = list(native.warnings)
        if ocr_omitted_pages:
            # Merge any parser-skipped/tail-cutoff pages with OCR-stopped pages into ONE unified notice
            all_missing: set[int] = set(ocr_omitted_pages)
            for pno in parse_meta.get("skipped_scan_pages") or []:
                if isinstance(pno, int) and pno > 0:
                    all_missing.add(pno)
            for ps in native.page_stats:
                rt = str(ps.get("route") or "")
                pno = ps.get("page")
                if isinstance(pno, int) and ("skipped" in rt or "omitted" in rt):
                    all_missing.add(pno)
            last_proc = parse_meta.get("last_processed_page")
            if not isinstance(last_proc, int):
                last_proc = parse_meta.get("pages_inspected")
            if isinstance(total_pages_meta, int) and isinstance(last_proc, int) and last_proc < total_pages_meta:
                all_missing.update(range(last_proc + 1, total_pages_meta + 1))

            # Drop superseded parser page-cutoff / scan-render-limit warnings so LLM never sees overlapping ranges
            final_warnings = [
                w for w in final_warnings
                if "未读入" not in w and "扫描页渲染上限" not in w
            ]
            miss_sorted = sorted(all_missing)
            miss_rng = _format_page_ranges(miss_sorted)
            tot_label = f"PDF 共 {total_pages_meta} 页，" if total_pages_meta else ""
            if ocr_stop_reason == "wall_timeout":
                final_warnings.append(
                    f"{tot_label}触及单文档总耗时上限（{doc_wall_s:g} 秒），OCR 提前停止，"
                    f"共缺失 {len(miss_sorted)} 页（{miss_rng}）未读入。"
                )
            else:
                final_warnings.append(
                    f"{tot_label}累计提取文本（含扫描页 OCR）触及单次字符预算上限（{max_text_chars:,} 字符），"
                    f"共缺失 {len(miss_sorted)} 页（{miss_rng}）未读入。"
                )
        elif embed_timeout_omitted > 0:
            final_warnings.append(
                f"触及单文档总耗时上限（{doc_wall_s:g} 秒），已跳过后续 {embed_timeout_omitted} 处插图路由（其余原生文本已完整保留）。"
            )

        if not dry_run and (stream2_omitted_count > 0 or pre_pruned_count > 0):
            # Replace lower-level candidate-pool notice with a single unified visual-budget summary
            final_warnings = [w for w in final_warnings if "候选池上限" not in w]
            kept_n = len(vlm_images)
            omitted_vis = total_visuals_omitted
            final_warnings.append(
                f"共检测到 {kept_n + omitted_vis} 处视觉组件，受单文档视觉上限（{max_vlm_images} 张）限制"
                f"保留 {kept_n} 张高价值图表，其余 {omitted_vis} 处已在原位标注省略。"
            )

        routes_used = [it["route"] for it in items_meta if it["route"] != "omitted_visual"]
        if native.file_kind != "image" and native.markdown_sections and not routes_used:
            primary = f"native_{native.file_kind}"
        elif native.file_kind != "image" and native.markdown_sections:
            primary = f"hybrid_native+{routes_used[0]}"
        elif len(set(routes_used)) == 1:
            primary = routes_used[0]
        elif routes_used:
            primary = "mixed(" + ",".join(sorted(set(routes_used))) + ")"
        elif wall_timeout_hit:
            primary = "budget_timeout"
        else:
            primary = "empty"

        if wall_timeout_hit and primary != "budget_timeout":
            primary = f"partial_timeout+{primary}"

        total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        final_stop_reason = ocr_stop_reason or parse_meta.get("stop_reason")
        if wall_timeout_hit and not final_stop_reason:
            final_stop_reason = "wall_timeout"

        pages_emitted_base = parse_meta.get("pages_emitted")
        if isinstance(pages_emitted_base, int):
            pages_emitted_final = max(0, pages_emitted_base - len(ocr_omitted_pages))
        else:
            pages_emitted_final = len(native.page_stats)

        budget_summary = {
            "total_pages": total_pages_meta,
            "pages_inspected": parse_meta.get("pages_inspected"),
            "pages_emitted": pages_emitted_final,
            "last_processed_page": parse_meta.get("last_processed_page"),
            "text_chars": len(res_markdown) if not dry_run else cum_text_chars,
            "max_text_chars": max_text_chars if native.file_kind == "pdf" else self.cfg.text_max_chars,
            "vlm_images_detected": total_visuals_detected,
            "vlm_images_kept": len(vlm_images),
            "vlm_images_omitted": total_visuals_omitted,
            "max_vlm_images": max_vlm_images if native.file_kind != "image" else None,
            "ocr_pages_routed": ocr_pages_routed,
            "ocr_pages_skipped": len(ocr_omitted_pages) + int(parse_meta.get("scanned_pages_skipped", 0) or 0),
            "stopped_reason": final_stop_reason,
            "wall_timeout_hit": wall_timeout_hit,
            "elapsed_ms": total_ms,
        }

        result = DocumentRouteResult(
            filename=filename,
            file_kind=native.file_kind,
            primary_route=primary,
            markdown=res_markdown,
            images_for_vlm=vlm_images,
            ordered_blocks=ordered_blocks,
            items=items_meta,
            page_stats=native.page_stats,
            warnings=final_warnings,
            budget_summary=budget_summary,
            total_ms=total_ms,
            cache_hit=False,
        )

        # NEVER cache wall-clock-truncated results (load-dependent partial truncation would poison future idle hits).
        if use_cache and not wall_timeout_hit:
            entry_bytes = _estimate_result_bytes(result)
            max_single = max(1, self.cfg.result_cache_max_bytes // 2)
            if entry_bytes <= max_single:
                with self._cache_lock:
                    old = self._cache.pop(cache_key, None)
                    if old is not None:
                        self._cache_bytes = max(0, self._cache_bytes - old[1])
                    self._cache[cache_key] = (result, entry_bytes)
                    self._cache_bytes += entry_bytes
                    self._cache.move_to_end(cache_key)
                    while (
                        len(self._cache) > self.cfg.result_cache_size
                        or self._cache_bytes > self.cfg.result_cache_max_bytes
                    ):
                        _, (_, evicted_sz) = self._cache.popitem(last=False)
                        self._cache_bytes = max(0, self._cache_bytes - evicted_sz)

        return result
