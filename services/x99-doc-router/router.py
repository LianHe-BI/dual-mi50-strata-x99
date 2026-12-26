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
from pathlib import Path
import threading
import time
from typing import Any

import cv2
import numpy as np

from config import DocRouterConfig, RouterThresholds
from engines import OfflineEnginePool, _box_xyxy, _ioa_box_in_region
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
    keep_original_image: bool = False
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
    total_ms: float = 0.0
    cache_hit: bool = False


def infer_prompt_intent(prompt_text: str) -> str | None:
    low = (prompt_text or "").lower()
    if not low.strip():
        return None
    if any(k in low for k in PIPELINE_INTENT_CUES):
        return "pipeline"
    if any(k in low for k in DIRECT_INTENT_CUES):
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


def _estimate_result_bytes(res: DocumentRouteResult) -> int:
    sz = len(res.markdown.encode("utf-8", errors="ignore")) + 1024
    seen_urls: set[int] = set()
    for im in res.images_for_vlm:
        du = im.get("data_url")
        if isinstance(du, str) and id(du) not in seen_urls:
            seen_urls.add(id(du))
            sz += len(du)
    for blk in res.ordered_blocks:
        if blk.get("type") == "image":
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

    def route_image(
        self,
        img_item: ExtractedImage,
        mode: str = "auto",
        prompt_text: str = "",
        batch_size: int = 1,
        dry_run: bool = False,
    ) -> RoutedImageResult:
        th = self.cfg.thresholds
        t_start = time.perf_counter()
        eff_mode = normalize_mode(mode, prompt_text)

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

        boxes, names, scores, lay_ms = self.pool.run_layout(color_bgr)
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

        t_ocr_pre0 = time.perf_counter()
        ocr_bgr = build_ocr_channel(color_bgr, q, th)
        ocr_pre_ms = round((time.perf_counter() - t_ocr_pre0) * 1000.0, 1)
        if q.needs_dual_channel:
            self._inc("dual_channel_triggered")

        kept_figs = list(merged_figs[: th.max_crops_per_page])

        ocr_input = ocr_bgr.copy()
        for fig in kept_figs:
            for pbox in fig.get("pure_fig_boxes") or [fig["box"]]:
                fx1, fy1, fx2, fy2 = [int(v) for v in pbox]
                cv2.rectangle(ocr_input, (max(0, fx1), max(0, fy1)), (min(iw, fx2), min(ih, fy2)), (255, 255, 255), thickness=-1)

        ocr_boxes, ocr_txts, ocr_scores, ocr_ms = self.pool.run_ocr(ocr_input)
        ocr_items: list[tuple[tuple[float, float, float, float], str, float]] = [
            (_box_xyxy(ob), txt, sc) for ob, txt, sc in zip(ocr_boxes, ocr_txts, ocr_scores)
        ]

        crops = crop_clean_charts_from_color(color_bgr, kept_figs, img_item.label, th)
        for cobj in crops:
            cobj["bbox_norm"] = _bbox_to_norm(cobj["bbox"], iw, ih)
            cobj["position_note"] = format_spatial_position(cobj["bbox_norm"], img_item.position_note or "页内")
        if crops:
            self._inc("charts_cropped", len(crops))

        used_ocr = [False] * len(ocr_items)
        table_ms_total = 0.0
        extra_fallback_crops: list[dict[str, Any]] = []
        md_blocks: list[str] = []
        flow_blocks: list[dict[str, Any]] = []
        fig_emitted: set[int] = set()

        def _append_text(t: str) -> None:
            md_blocks.append(t)
            flow_blocks.append({"type": "text", "text": t})

        def _append_inline_crop(cobj: dict[str, Any], source: str, desc_prefix: str) -> None:
            pos = cobj.get("position_note") or format_spatial_position(cobj.get("bbox_norm"), "页内")
            tag = f"> [{desc_prefix} `{cobj['id']}` · {pos} · {cobj['width']}×{cobj['height']}]"
            md_blocks.append(tag)
            flow_blocks.append({"type": "text", "text": tag})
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
            })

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
                        tbl_md, tms = self.pool.run_table_markdown(tcrop_ocr, rel_items)
                    except Exception:
                        tbl_md, tms = None, 0.0
                table_ms_total += tms

                if tbl_md:
                    self._inc("tables_extracted")
                    _append_text(tbl_md)
                else:
                    tcrop_color = color_bgr[ty1:ty2, tx1:tx2]
                    if tcrop_color.size > 0 and len(crops) + len(extra_fallback_crops) < th.max_crops_per_page + 1:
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

        all_crops = crops + extra_fallback_crops
        md_text = "\n\n".join(md_blocks).strip()
        ocr_chars = sum(len("".join(str(t).split())) for t in ocr_txts)
        ocr_mean_conf = round(float(np.mean(ocr_scores)), 3) if ocr_scores else 0.0
        features["ocr_lines"] = len(ocr_txts)
        features["ocr_chars"] = ocr_chars
        features["ocr_mean_conf"] = ocr_mean_conf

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
            ordered_blocks=_merge_adjacent_text_blocks(page_flow),
            keep_original_image=False,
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
    ) -> DocumentRouteResult:
        self._inc("requests_total", dry_run=dry_run)
        t0 = time.perf_counter()

        eff_mode = normalize_mode(mode, prompt_text)
        ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
        mime_main = (mime or "").lower().split(";")[0].strip()
        batch_bucket = "batch" if batch_hint >= self.cfg.thresholds.batch_min_images else "single"
        cache_key = f"{hashlib.sha256(data).hexdigest()}:{ext}:{mime_main}:{eff_mode}:{batch_bucket}:{self.cfg.pdf_backend}"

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
                        total_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                        cache_hit=True,
                    )

        native = parse_document_native(data, filename, mime, self.cfg)
        if native.markdown_sections:
            self._inc("native_extract", dry_run=dry_run)

        md_parts = list(native.markdown_sections)
        vlm_images: list[dict[str, Any]] = []
        raw_ordered: list[dict[str, Any]] = []
        items_meta: list[dict[str, Any]] = []
        eff_batch = max(batch_hint, len(native.images_to_route))

        # Route all images first (mapped by index) so content_flow can splice them in exact document order!
        routed_by_idx: dict[int, RoutedImageResult] = {}
        for idx, im_item in enumerate(native.images_to_route):
            rr = self.route_image(
                im_item,
                mode=eff_mode,
                prompt_text=prompt_text,
                batch_size=eff_batch,
                dry_run=dry_run,
            )
            routed_by_idx[idx] = rr
            if rr.markdown:
                md_parts.append(rr.markdown)
            if not dry_run:
                if rr.keep_original_image:
                    vlm_images.append({
                        "id": im_item.label,
                        "source": rr.route,
                        "bbox_norm": im_item.bbox_norm,
                        "position_note": im_item.position_note,
                        "width": im_item.width,
                        "height": im_item.height,
                        "data_url": _encode_image_data_url(im_item.data, im_item.mime),
                    })
                for c in rr.crops:
                    vlm_images.append({
                        "id": c["id"],
                        "source": "table_fallback" if "table_fallback" in (c.get("labels") or []) else "chart_crop",
                        "bbox_norm": c.get("bbox_norm"),
                        "position_note": c.get("position_note", ""),
                        "width": c["width"],
                        "height": c["height"],
                        "labels": c.get("labels", []),
                        "data_url": c["data_url"],
                    })
            items_meta.append({
                "label": rr.label,
                "route": rr.route,
                "reason": rr.reason,
                "keep_original_image": rr.keep_original_image,
                "crops": len(rr.crops),
                "features": rr.features,
                "timings_ms": rr.timings_ms,
            })

        # Build truly interleaved ordered_blocks from native.content_flow
        if not dry_run:
            flow = native.content_flow or (
                [{"type": "text", "text": s} for s in native.markdown_sections]
                + [{"type": "image_ref", "index": i} for i in range(len(native.images_to_route))]
            )
            vlm_by_id = {im["id"]: im for im in vlm_images}
            for node in flow:
                if node.get("type") == "text":
                    raw_ordered.append({"type": "text", "text": node["text"]})
                elif node.get("type") == "image_ref":
                    i_idx = int(node["index"])
                    im_item = native.images_to_route[i_idx]
                    rr = routed_by_idx[i_idx]
                    if rr.keep_original_image:
                        if im_item.position_note:
                            raw_ordered.append({
                                "type": "text",
                                "text": f"> [原位插图 `{im_item.label}` · {im_item.position_note} · {im_item.width}×{im_item.height}]",
                            })
                        if rr.markdown:
                            raw_ordered.append({"type": "text", "text": rr.markdown})
                        vimg = vlm_by_id.get(im_item.label)
                        if vimg is not None:
                            raw_ordered.append({"type": "image", **vimg})
                    elif rr.ordered_blocks:
                        raw_ordered.extend(rr.ordered_blocks)
                    elif rr.markdown:
                        raw_ordered.append({"type": "text", "text": rr.markdown})

        ordered_blocks = _merge_adjacent_text_blocks(raw_ordered)

        routes_used = [it["route"] for it in items_meta]
        if native.file_kind != "image" and native.markdown_sections and not routes_used:
            primary = f"native_{native.file_kind}"
        elif native.file_kind != "image" and native.markdown_sections:
            primary = f"hybrid_native+{routes_used[0]}"
        elif len(set(routes_used)) == 1:
            primary = routes_used[0]
        elif routes_used:
            primary = "mixed(" + ",".join(sorted(set(routes_used))) + ")"
        else:
            primary = "empty"

        result = DocumentRouteResult(
            filename=filename,
            file_kind=native.file_kind,
            primary_route=primary,
            markdown="\n\n---\n\n".join(p for p in md_parts if p).strip(),
            images_for_vlm=vlm_images,
            ordered_blocks=ordered_blocks,
            items=items_meta,
            page_stats=native.page_stats,
            warnings=native.warnings,
            total_ms=round((time.perf_counter() - t0) * 1000.0, 1),
            cache_hit=False,
        )

        if use_cache:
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
