"""Zero-OCR native document parsers with true inline spatial ordering & pluggable PDF backend.

Supports digital PDF, DOCX, XLSX, PPTX, HTML, CSV/TSV, JSON, and plain text.
Preserves exact document reading order (`content_flow`) and page-relative spatial coordinates (`bbox_norm`)
so images/charts stay interleaved at their exact original positions between surrounding paragraphs.
"""
from __future__ import annotations

from collections import deque
import csv
import ctypes
from dataclasses import dataclass, field
import hashlib
from html.parser import HTMLParser
import io
from itertools import islice
import json
import re
import threading
import time
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps
try:
    import pypdfium2 as pdfium  # Apache-2.0 / BSD-3-Clause (default permissive PDF engine)
    import pypdfium2.raw as pdfium_c
except ImportError:  # pragma: no cover
    pdfium = None  # type: ignore[assignment]
    pdfium_c = None  # type: ignore[assignment]
try:
    import pymupdf as fitz  # Optional legacy backend (AGPL-3.0, not required in production)
except ImportError:  # pragma: no cover
    fitz = None  # type: ignore[assignment]
from docx import Document as DocxDocument
from docx.document import Document as _DocxDocType
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from openpyxl import load_workbook
from pptx import Presentation

from config import DocRouterConfig, RouterThresholds


# PDFium's C++ library is NOT thread-safe even across distinct PdfDocument instances
# (https://pypdfium2.readthedocs.io/en/stable/python_api.html#incompatibility-with-threading).
# Serialize ONLY bounded PDFium C-API extraction/rendering chunks using a strict FIFO fair gate
# so a large PDF cannot starve concurrent short PDFs via futex greedy re-acquisition, while table/block
# assembly, PNG encoding, ONNX OCR/layout, and upstream LLM inference remain fully concurrent.
class _FairPdfiumGate:
    """Strict FIFO fair lock for PDFium C-API access (duck-types threading.Lock)."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque[object] = deque()
        self._held = False

    def locked(self) -> bool:
        with self._cond:
            return self._held

    def acquire(self, blocking: bool = True, timeout: float = -1.0) -> bool:
        ticket = object()
        with self._cond:
            if not self._held and not self._queue:
                self._held = True
                return True
            if not blocking:
                return False
            self._queue.append(ticket)
            deadline = None if timeout is None or timeout < 0 else (time.monotonic() + timeout)
            try:
                while self._held or self._queue[0] is not ticket:
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0.0:
                            self._queue.remove(ticket)
                            if not self._held and self._queue:
                                self._cond.notify_all()
                            return False
                        self._cond.wait(rem)
                    else:
                        self._cond.wait()
                self._queue.popleft()
                self._held = True
                return True
            except BaseException:
                if ticket in self._queue:
                    self._queue.remove(ticket)
                    if not self._held and self._queue:
                        self._cond.notify_all()
                raise

    def release(self) -> None:
        with self._cond:
            if not self._held:
                raise RuntimeError("release unlocked _FairPdfiumGate")
            self._held = False
            if self._queue:
                self._cond.notify_all()

    def __enter__(self) -> "_FairPdfiumGate":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


_PDFIUM_LOCK = _FairPdfiumGate()

_CHUNK_MAX_SCAN_RENDERS = 2
_CHUNK_MAX_RAW_PIXELS = 16_000_000
_CHUNK_MAX_HOLD_S = 0.25


def _format_page_range_span(start_page: int, end_page: int) -> str:
    if start_page >= end_page:
        return f"第 {start_page} 页"
    return f"第 {start_page}–{end_page} 页"


def _format_page_ranges(pages: list[int]) -> str:
    if not pages:
        return ""
    sp = sorted(set(int(p) for p in pages if int(p) > 0))
    if not sp:
        return ""
    spans: list[str] = []
    a = b = sp[0]
    for p in sp[1:]:
        if p == b + 1:
            b = p
        else:
            spans.append(_format_page_range_span(a, b))
            a = b = p
    spans.append(_format_page_range_span(a, b))
    return "、".join(spans)


def _format_pdf_truncation_warning(
    total_pages: int,
    limit: int,
    *,
    reason: str = "pdf_max_pages",
    max_chars: int | None = None,
    max_s: float | None = None,
    page1_overflow: bool = False,
) -> str:
    total_pages = max(0, int(total_pages))
    parsed = max(0, min(total_pages, int(limit)))
    omitted = max(0, total_pages - parsed)
    if parsed <= 0:
        parsed_range = " 0 页（未解析完整页）"
    elif parsed == 1:
        parsed_range = "第 1 页"
    else:
        parsed_range = f"第 1–{parsed} 页"
    miss_range = _format_page_range_span(parsed + 1, total_pages) if omitted > 0 else ""

    if reason == "pdf_max_text_chars":
        cap_str = f"{int(max_chars):,}" if max_chars is not None else "上限"
        if page1_overflow:
            ov_p = max(1, parsed)
            tail = f"且缺失后 {omitted} 页（{miss_range}）未读入。" if omitted > 0 else "。"
            return (
                f"PDF 共 {total_pages} 页，第 {ov_p} 页文本即超出单次字符预算上限（{cap_str} 字符），"
                f"已截断第 {ov_p} 页尾部文本{tail}"
            )
        return (
            f"PDF 共 {total_pages} 页，已提取文本触及单次字符预算上限（{cap_str} 字符），"
            f"仅解析{parsed_range}，缺失后 {omitted} 页（{miss_range}）未读入。"
        )
    if reason == "pdf_max_parse_s":
        sec_str = f"{float(max_s):g}" if max_s is not None else "上限"
        return (
            f"PDF 共 {total_pages} 页，解析耗时触及单次时间预算上限（{sec_str} 秒），"
            f"仅解析{parsed_range}，缺失后 {omitted} 页（{miss_range}）未读入。"
        )
    if reason == "pdf_hard_max_pages":
        if parsed <= 0:
            return f"PDF 共 {total_pages} 页，超出安全硬上限（0 页），全部 {total_pages} 页未读入。"
        return (
            f"PDF 共 {total_pages} 页，超出安全硬上限（{parsed} 页），"
            f"仅解析{parsed_range}，缺失后 {omitted} 页（{miss_range}）未读入。"
        )
    # Default / explicit legacy pdf_max_pages (exact backward-compatible contract)
    if parsed <= 0:
        return (
            f"PDF 共 {total_pages} 页，单次处理上限为 0 页，"
            f"全部 {total_pages} 页（{_format_page_range_span(1, total_pages)}）未读入。"
        )
    return (
        f"PDF 共 {total_pages} 页，超出单次处理上限（{parsed} 页），"
        f"仅解析{parsed_range}，缺失后 {omitted} 页（{miss_range}）未读入。"
    )


def _format_skipped_scans_warning(total_pages: int, skipped_pages: list[int], max_render: int) -> str:
    ranges = _format_page_ranges(skipped_pages)
    return (
        f"PDF 共 {total_pages} 页，其中 {len(skipped_pages)} 个扫描/图像页（{ranges}）"
        f"超出单次扫描页渲染上限（{max_render} 页），已跳过视觉渲染（其余原生文本页已照常提取）。"
    )


def _format_candidate_eviction_warning(total_candidates: int, cap: int, evicted: int) -> str:
    return (
        f"PDF 共检出 {total_candidates} 处插图/图表组件，超出候选池上限（{cap} 处），"
        f"已优先保留高价值图表，其余 {evicted} 处已在原位标注省略。"
    )


_SAFE_TEXT_KINDS: dict[str, str] = {
    ".txt": "txt",
    ".md": "md",
    ".markdown": "md",
    ".csv": "csv",
    ".tsv": "tsv",
    ".html": "html",
    ".htm": "html",
    ".json": "json",
    ".py": "code",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".log": "log",
    ".xml": "xml",
}


@dataclass
class ExtractedImage:
    """An embedded raster image, rendered vector chart, or scanned PDF page ready for the 3-tier router."""
    data: bytes
    mime: str
    label: str
    width: int
    height: int
    page_num: int | None = None
    is_scanned_page: bool = False
    bbox_norm: list[float] | None = None  # [x0/W, y0/H, x1/W, y1/H] in [0, 1]
    position_note: str = ""
    source_kind: str = "embedded_image"  # "embedded_image" | "vector_chart" | "scanned_page" | "image"
    page_area_ratio: float = 0.0
    total_pages: int | None = None
    priority_score: float = 0.0
    omitted_reason: str | None = None


@dataclass
class NativeParseResult:
    """Result of native parsing with exact inline reading-order flow (`content_flow`)."""
    file_kind: str
    markdown_sections: list[str] = field(default_factory=list)
    images_to_route: list[ExtractedImage] = field(default_factory=list)
    content_flow: list[dict[str, Any]] = field(default_factory=list)
    page_stats: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    parse_meta: dict[str, Any] = field(default_factory=dict)


def format_spatial_position(bbox_norm: list[float] | None, scope_prefix: str = "") -> str:
    """Format normalized [x0, y0, x1, y1] coordinates into a compact LLM-friendly spatial tag."""
    parts: list[str] = []
    if scope_prefix:
        parts.append(scope_prefix)
    if bbox_norm and len(bbox_norm) == 4:
        x0, y0, x1, y1 = [max(0.0, min(1.0, float(v))) for v in bbox_norm]
        cx = (x0 + x1) * 0.5
        cy = (y0 + y1) * 0.5
        bw = max(0.0, x1 - x0)
        if cy < 0.33:
            v_band = "上部"
        elif cy > 0.67:
            v_band = "下部"
        else:
            v_band = "中部"
        if bw < 0.55:
            if cx < 0.45:
                h_band = "左侧"
            elif cx > 0.55:
                h_band = "右侧"
            else:
                h_band = "居中"
            region = f"{h_band}{v_band}"
        else:
            region = v_band
        parts.append(f"{region} (x={int(round(x0*100))}%–{int(round(x1*100))}%, y={int(round(y0*100))}%–{int(round(y1*100))}%)")
    return " · ".join(parts)


def _escape_md_cell(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).replace("\r\n", "\n").replace("\r", "\n").strip()
    s = re.sub(r"\s*\n\s*", "<br>", s)
    return s.replace("|", "\\|")


def rows_to_markdown_table(rows: list[list[Any]]) -> str:
    if not rows:
        return ""
    max_cols = max(len(r) for r in rows)
    if max_cols == 0:
        return ""
    norm = [list(r) + [""] * (max_cols - len(r)) for r in rows]
    norm = [r for r in norm if any(str(c or "").strip() for c in r)]
    if not norm:
        return ""
    hdr = "| " + " | ".join(_escape_md_cell(c) for c in norm[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(max_cols)) + " |"
    body = ["| " + " | ".join(_escape_md_cell(c) for c in r) + " |" for r in norm[1:]]
    return "\n".join([hdr, sep] + body)


def _gibberish_ratio(text: str) -> float:
    cleaned = "".join(ch for ch in text if not ch.isspace())
    if not cleaned:
        return 1.0
    bad = 0
    for ch in cleaned:
        cp = ord(ch)
        if ch == "\ufffd" or (0xE000 <= cp <= 0xF8FF) or (cp < 0x20):
            bad += 1
    return bad / len(cleaned)


def decode_image_to_bgr_safe(img_bytes: bytes) -> np.ndarray | None:
    """Decode raster bytes respecting EXIF orientation and compositing RGBA alpha over white."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as pil_im:
            pil_im = ImageOps.exif_transpose(pil_im)
            if pil_im.mode in ("RGBA", "LA") or (pil_im.mode == "P" and "transparency" in pil_im.info):
                rgba = pil_im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = np.asarray(bg, dtype=np.uint8)
            else:
                rgb = np.asarray(pil_im.convert("RGB"), dtype=np.uint8)
            if rgb.size == 0:
                return None
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    except Exception:
        arr = np.frombuffer(img_bytes, dtype=np.uint8)
        im = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        return im if (im is not None and im.size > 0) else None


def _normalize_to_png_or_jpeg(img_bytes: bytes) -> tuple[bytes, str, int, int] | None:
    """Validate raster bytes, return EXIF-consistent (bytes, mime, width, height)."""
    bgr = decode_image_to_bgr_safe(img_bytes)
    if bgr is None:
        return None
    h, w = int(bgr.shape[0]), int(bgr.shape[1])

    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            exif_ori = raw_im.getexif().get(274, 1)
            has_alpha = raw_im.mode in ("RGBA", "LA") or (raw_im.mode == "P" and "transparency" in raw_im.info)
            if exif_ori == 1 and not has_alpha and raw_im.size == (w, h):
                if img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                    return img_bytes, "image/png", w, h
                if img_bytes[:3] == b"\xff\xd8\xff":
                    return img_bytes, "image/jpeg", w, h
    except Exception:
        pass

    ok, enc = cv2.imencode(".png", bgr)
    if not ok:
        return None
    return enc.tobytes(), "image/png", w, h


def _is_cjk_or_fullwidth(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x2E80 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF00 <= cp <= 0xFFEF
        or 0x3000 <= cp <= 0x303F
    )


def _join_pdf_words(words: list[tuple[float, float, float, float, float, float, str, bool]]) -> str:
    """Join sorted words on one visual line trusting PDFium's advance-width spaces (no CJK/CID fake spaces)."""
    if not words:
        return ""
    out: list[str] = [words[0][6]]
    prev = words[0]
    for cur in words[1:]:
        prev_txt = prev[6]
        cur_txt = cur[6]
        gap = cur[0] - prev[2]
        fsz_ref = max(prev[5], cur[5], 6.0)
        had_space = cur[7]
        need_space = False
        if had_space:
            if _is_cjk_or_fullwidth(prev_txt[-1]) and _is_cjk_or_fullwidth(cur_txt[0]) and gap < fsz_ref * 0.35:
                need_space = False
            else:
                need_space = True
        else:
            # Trust PDFium's native character stream: only synthesize a space on genuine wide visual jumps
            if gap >= max(8.0, fsz_ref * 1.15):
                need_space = True
        if need_space:
            out.append(" ")
        out.append(cur_txt)
        prev = cur
    return "".join(out)


def _sort_and_emit_spatial_page(
    hdr_line: str,
    spatial_elems: list[tuple[float, float, int, Any, float]],
    pw: float,
    res: NativeParseResult,
    *,
    page_num: int | None = None,
    max_text_chars: int | None = None,
) -> int:
    """Column-aware spatial reading order (normalized to x in [0, pw]) emitting exact inline content_flow.

    Returns total text characters emitted (excluding image anchors, which router.py controls via image_ref).
    """
    left_txt = [e for e in spatial_elems if e[2] == 0 and e[4] <= pw * 0.52 and (e[4] - e[1]) < pw * 0.50]
    right_txt = [e for e in spatial_elems if e[2] == 0 and e[1] >= pw * 0.48 and (e[4] - e[1]) < pw * 0.50]
    is_two_col = len(left_txt) >= 3 and len(right_txt) >= 3
    top_col_y = min((e[0] for e in left_txt + right_txt), default=0.0) if is_two_col else 0.0

    def _elem_sort_key(e: tuple[float, float, int, Any, float]) -> tuple[int, int, float, int]:
        y0, x0, ekind, _ep, x1 = e
        if not is_two_col:
            return (0, round(y0 / 12.0), x0, ekind)
        span_w = x1 - x0
        if span_w >= pw * 0.55:
            band = 0 if y0 <= top_col_y + 12.0 else 3
            return (band, round(y0 / 12.0), x0, ekind)
        col = 1 if (x0 + x1) * 0.5 < pw * 0.50 else 2
        return (col, round(y0 / 12.0), x0, ekind)

    spatial_elems.sort(key=_elem_sort_key)

    def _mk_text_node(txt: str) -> dict[str, Any]:
        node: dict[str, Any] = {"type": "text", "text": txt}
        if page_num is not None:
            node["page_num"] = page_num
        return node

    def _mk_img_node(idx: int) -> dict[str, Any]:
        node: dict[str, Any] = {"type": "image_ref", "index": idx}
        if page_num is not None:
            node["page_num"] = page_num
        return node

    page_md_parts: list[str] = [hdr_line]
    res.content_flow.append(_mk_text_node(hdr_line))
    emitted_chars = len(hdr_line)

    for _y, _x, ekind, epayload, _x1 in spatial_elems:
        if ekind in (0, 1):
            piece = str(epayload)
            if max_text_chars is not None:
                rem = max_text_chars - emitted_chars
                if rem <= 0:
                    continue
                if len(piece) > rem:
                    piece = piece[:rem].rstrip()
                    if not piece:
                        continue
            page_md_parts.append(piece)
            res.content_flow.append(_mk_text_node(piece))
            emitted_chars += len(piece) + 2
        else:
            img_idx, label, pos_note, iw, ih = epayload
            im_obj = res.images_to_route[img_idx]
            if im_obj.omitted_reason:
                anchor = f"> [省略次要插图 `{label}` · {pos_note} · {iw}×{ih}（超出候选池上限）]"
            else:
                anchor = f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]"
            page_md_parts.append(anchor)
            res.content_flow.append(_mk_img_node(img_idx))

    res.markdown_sections.append("\n\n".join(page_md_parts))
    return emitted_chars


def _pdf_box_to_topdown(
    l: float, b: float, r: float, t: float,
    ox: float, oy: float, pw: float, ph: float, rot: int,
) -> tuple[float, float, float, float]:
    """Convert PDF bottom-up user coordinates into normalized top-down [0..pw] x [0..ph] coordinates."""
    rot = int(rot) % 360
    if rot == 90:
        x0, x1 = b - oy, t - oy
        y0, y1 = l - ox, r - ox
    elif rot == 180:
        x0, x1 = (ox + pw) - r, (ox + pw) - l
        y0, y1 = b - oy, t - oy
    elif rot == 270:
        x0, x1 = (oy + pw) - t, (oy + pw) - b
        y0, y1 = (ox + ph) - r, (ox + ph) - l
    else:
        x0, x1 = l - ox, r - ox
        y0, y1 = (oy + ph) - t, (oy + ph) - b
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _pdf_point_to_topdown(
    px: float, py: float, ox: float, oy: float, pw: float, ph: float, rot: int
) -> tuple[float, float]:
    rot = int(rot) % 360
    if rot == 90:
        return (py - oy, px - ox)
    if rot == 180:
        return ((ox + pw) - px, py - oy)
    if rot == 270:
        return ((oy + pw) - py, (ox + ph) - px)
    return (px - ox, (oy + ph) - py)


def _pdfium_extract_page_words(
    tp: Any, ox: float, oy: float, pw: float, ph: float, rot: int
) -> list[tuple[float, float, float, float, float, float, str, bool]]:
    """Extract words via PDFium C++ char stream with exact baseline origin and space preservation."""
    n = pdfium_c.FPDFText_CountChars(tp.raw)
    if n <= 0:
        return []
    l = ctypes.c_double()
    r = ctypes.c_double()
    b = ctypes.c_double()
    t = ctypes.c_double()
    ox_c = ctypes.c_double()
    oy_c = ctypes.c_double()
    get_uni = pdfium_c.FPDFText_GetUnicode
    get_box = pdfium_c.FPDFText_GetCharBox
    get_ori = pdfium_c.FPDFText_GetCharOrigin
    get_fsz = pdfium_c.FPDFText_GetFontSize
    raw_tp = tp.raw

    words: list[tuple[float, float, float, float, float, float, str, bool]] = []
    cur_chars: list[str] = []
    cur_x0 = cur_y0 = cur_x1 = cur_y1 = 0.0
    cur_base = 0.0
    cur_fsz = 8.0
    cur_had_space = False
    pending_space = False
    last_x1: float | None = None

    def flush() -> None:
        nonlocal cur_chars, last_x1, cur_had_space
        if cur_chars:
            words.append((cur_x0, cur_y0, cur_x1, cur_y1, cur_base, cur_fsz, "".join(cur_chars), cur_had_space))
            cur_chars = []
            cur_had_space = False
        last_x1 = None

    i = 0
    while i < n:
        u = get_uni(raw_tp, i)
        if u in (0, 9, 10, 13, 32, 0xFFFE):
            flush()
            pending_space = u in (9, 32)
            i += 1
            continue
        if u < 32:
            i += 1
            continue

        # Decode UTF-16 surrogate pairs returned by PDFium (e.g. mathematical italic U+1D70C, CJK Ext B, emoji)
        step = 1
        if 0xD800 <= u <= 0xDBFF:
            u2 = get_uni(raw_tp, i + 1) if (i + 1) < n else 0
            if 0xDC00 <= u2 <= 0xDFFF:
                cp = 0x10000 + ((u - 0xD800) << 10) + (u2 - 0xDC00)
                ch = chr(cp)
                step = 2
            else:
                ch = "\ufffd"
        elif 0xDC00 <= u <= 0xDFFF or u > 0x10FFFF:
            i += 1
            continue
        else:
            ch = chr(u)

        if not get_box(raw_tp, i, ctypes.byref(l), ctypes.byref(r), ctypes.byref(b), ctypes.byref(t)):
            i += step
            continue
        fsz = float(get_fsz(raw_tp, i) or 8.0)
        x0, y0, x1, y1 = _pdf_box_to_topdown(l.value, b.value, r.value, t.value, ox, oy, pw, ph, rot)
        if get_ori(raw_tp, i, ctypes.byref(ox_c), ctypes.byref(oy_c)):
            _bx, by = _pdf_point_to_topdown(ox_c.value, oy_c.value, ox, oy, pw, ph, rot)
        else:
            by = y1
        i += step

        if not cur_chars:
            cur_x0, cur_y0, cur_x1, cur_y1, cur_base, cur_fsz = x0, y0, x1, y1, by, fsz
            cur_had_space = pending_space
            pending_space = False
            cur_chars = [ch]
            last_x1 = x1
        else:
            fsz_ref = max(cur_fsz, fsz, 6.0)
            dy_base = abs(by - cur_base)
            dx_gap = x0 - (last_x1 if last_x1 is not None else x0)
            # Break word on line/column jump, genuine wide column/tab gap, or script shift
            # Trust PDFium's explicit u==32 stream for normal word spacing (preserves CJK CID halfwidth digits!)
            if dy_base > fsz_ref * 0.48 or dx_gap > max(8.0, fsz_ref * 1.15) or dx_gap < -fsz_ref * 0.6:
                flush()
                cur_x0, cur_y0, cur_x1, cur_y1, cur_base, cur_fsz = x0, y0, x1, y1, by, fsz
                cur_had_space = pending_space
                pending_space = False
                cur_chars = [ch]
                last_x1 = x1
            else:
                cur_x0 = min(cur_x0, x0)
                cur_y0 = min(cur_y0, y0)
                cur_x1 = max(cur_x1, x1)
                cur_y1 = max(cur_y1, y1)
                if fsz >= cur_fsz * 0.85:
                    cur_base = by
                    cur_fsz = max(cur_fsz, fsz)
                cur_chars.append(ch)
                last_x1 = max(last_x1 or x1, x1)
    flush()
    return words


def _find_whitespace_cuts(intervals: list[tuple[float, float]], min_gap: float) -> list[float]:
    if not intervals:
        return []
    ivs = sorted(intervals)
    merged: list[list[float]] = [list(ivs[0])]
    for a, b in ivs[1:]:
        if a <= merged[-1][1] + 0.01:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    cuts: list[float] = []
    for i in range(len(merged) - 1):
        if merged[i + 1][0] - merged[i][1] >= min_gap:
            cuts.append(0.5 * (merged[i][1] + merged[i + 1][0]))
    return cuts


def _dedup_1d_coords(vals: list[float], tol: float = 3.0) -> list[float]:
    if not vals:
        return []
    s = sorted(vals)
    clusters: list[list[float]] = [[s[0]]]
    for v in s[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _extract_gridded_tables_pdfium(
    words: list[tuple[float, float, float, float, float, float, str, bool]],
    hlines: list[tuple[float, float, float, float]],
    vlines: list[tuple[float, float, float, float]],
) -> list[tuple[tuple[float, float, float, float], str]]:
    """Detect gridded tables formed by intersecting horizontal & vertical vector rules."""
    if len(hlines) < 2 or len(vlines) < 2:
        return []
    nh = len(hlines)
    nv = len(vlines)
    if nh * nv > 250_000:
        # Guard against dense vector maps/CAD plots causing O(nh*nv) CPU spikes
        return []
    # Build bipartite adjacency between hlines [0..nh-1] and vlines [nh..nh+nv-1]
    adj: list[list[int]] = [[] for _ in range(nh + nv)]
    for hi, (hx0, hy0, hx1, hy1) in enumerate(hlines):
        hy = 0.5 * (hy0 + hy1)
        for vi, (vx0, vy0, vx1, vy1) in enumerate(vlines):
            vx = 0.5 * (vx0 + vx1)
            if (hx0 - 4.0) <= vx <= (hx1 + 4.0) and (vy0 - 4.0) <= hy <= (vy1 + 4.0):
                adj[hi].append(nh + vi)
                adj[nh + vi].append(hi)

    visited = [False] * (nh + nv)
    tables: list[tuple[tuple[float, float, float, float], str]] = []
    for start in range(nh + nv):
        if visited[start] or not adj[start]:
            continue
        comp_h: list[tuple[float, float, float, float]] = []
        comp_v: list[tuple[float, float, float, float]] = []
        stack = [start]
        visited[start] = True
        while stack:
            u = stack.pop()
            if u < nh:
                comp_h.append(hlines[u])
            else:
                comp_v.append(vlines[u - nh])
            for nxt in adj[u]:
                if not visited[nxt]:
                    visited[nxt] = True
                    stack.append(nxt)
        y_cuts = _dedup_1d_coords([0.5 * (h[1] + h[3]) for h in comp_h], tol=3.5)
        x_cuts = _dedup_1d_coords([0.5 * (v[0] + v[2]) for v in comp_v], tol=3.5)
        nrows = len(y_cuts) - 1
        ncols = len(x_cuts) - 1
        if nrows < 2 or ncols < 2 or nrows > 120 or ncols > 30:
            continue
        tx0, ty0, tx1, ty1 = x_cuts[0] - 3.0, y_cuts[0] - 3.0, x_cuts[-1] + 3.0, y_cuts[-1] + 3.0
        tw = [
            w for w in words
            if tx0 <= 0.5 * (w[0] + w[2]) <= tx1
            and ty0 <= 0.5 * (w[1] + w[3]) <= ty1
        ]
        if len(tw) < 3:
            continue
        grid_words: list[list[list[tuple[float, float, float, float, float, float, str, bool]]]] = [
            [[] for _ in range(ncols)] for _ in range(nrows)
        ]
        for w in tw:
            cx = 0.5 * (w[0] + w[2])
            cy = 0.5 * (w[1] + w[3])
            ri = next((r for r in range(nrows) if y_cuts[r] - 2.0 <= cy <= y_cuts[r + 1] + 2.0), None)
            ci = next((c for c in range(ncols) if x_cuts[c] - 2.0 <= cx <= x_cuts[c + 1] + 2.0), None)
            if ri is not None and ci is not None:
                grid_words[ri][ci].append(w)
        rows: list[list[str]] = []
        non_empty = 0
        for ri in range(nrows):
            row_cells: list[str] = []
            for ci in range(ncols):
                cws = grid_words[ri][ci]
                if not cws:
                    row_cells.append("")
                    continue
                cws.sort(key=lambda x: (round(x[4] / 3.0), x[0]))
                cell_txt = _join_pdf_words(cws).strip()
                if cell_txt:
                    non_empty += 1
                row_cells.append(cell_txt)
            if any(row_cells):
                rows.append(row_cells)
        if len(rows) >= 2 and non_empty >= 4:
            md = rows_to_markdown_table(rows)
            if md:
                tables.append(((tx0, ty0, tx1, ty1), md))
    return tables


def _extract_booktabs_tables_pdfium(
    words: list[tuple[float, float, float, float, float, float, str, bool]],
    hlines: list[tuple[float, float, float, float]],
    used_bboxes: list[tuple[float, float, float, float]],
    pw: float,
    ph: float,
    th: RouterThresholds | None = None,
) -> list[tuple[tuple[float, float, float, float], str]]:
    """Detect academic 3-line / horizontal-rule (booktabs) tables via baseline-origin XY whitespace cuts."""
    if th is None:
        th = RouterThresholds()
    # Filter to wide horizontal rules not already inside a gridded table
    wide: list[tuple[float, float, float, float]] = []
    min_rule_w = max(120.0, pw * 0.30)
    for hl in hlines:
        if (hl[2] - hl[0]) < min_rule_w:
            continue
        hcx = 0.5 * (hl[0] + hl[2])
        hcy = 0.5 * (hl[1] + hl[3])
        if any((b[0] - 4.0) <= hcx <= (b[2] + 4.0) and (b[1] - 4.0) <= hcy <= (b[3] + 4.0) for b in used_bboxes):
            continue
        wide.append(hl)
    if len(wide) < 2:
        return []
    # Deduplicate rules at almost identical y
    wide.sort(key=lambda h: (0.5 * (h[1] + h[3]), h[0]))
    dedup_h: list[tuple[float, float, float, float]] = [wide[0]]
    for hl in wide[1:]:
        prev = dedup_h[-1]
        if abs(0.5 * (hl[1] + hl[3]) - 0.5 * (prev[1] + prev[3])) <= 3.5:
            dedup_h[-1] = (min(prev[0], hl[0]), min(prev[1], hl[1]), max(prev[2], hl[2]), max(prev[3], hl[3]))
        else:
            dedup_h.append(hl)
    if len(dedup_h) < 2:
        return []

    # Group consecutive rules with overlapping X-spans
    groups: list[list[tuple[float, float, float, float]]] = [[dedup_h[0]]]
    for hl in dedup_h[1:]:
        prev = groups[-1][-1]
        ov = min(prev[2], hl[2]) - max(prev[0], hl[0])
        min_w = max(1.0, min(prev[2] - prev[0], hl[2] - hl[0]))
        dy = 0.5 * (hl[1] + hl[3]) - 0.5 * (prev[1] + prev[3])
        if ov / min_w >= 0.70 and 8.0 <= dy <= ph * 0.85:
            groups[-1].append(hl)
        else:
            groups.append([hl])

    # Split stacked independent booktabs tables and strip detached page header/footer separator lines
    refined_groups: list[list[tuple[float, float, float, float]]] = []
    for grp in groups:
        # Trim leading page-header rule or trailing page-footer rule separated by wide prose gap from inner table
        trimmed = list(grp)
        edge_gap = max(th.booktabs_edge_gap_pt, ph * th.booktabs_edge_gap_ratio)
        while len(trimmed) >= 3:
            y0 = 0.5 * (trimmed[0][1] + trimmed[0][3])
            y1 = 0.5 * (trimmed[1][1] + trimmed[1][3])
            if y0 < ph * th.booktabs_header_y_ratio and (y1 - y0) > edge_gap:
                trimmed.pop(0)
            else:
                break
        while len(trimmed) >= 3:
            y_last = 0.5 * (trimmed[-1][1] + trimmed[-1][3])
            y_prev = 0.5 * (trimmed[-2][1] + trimmed[-2][3])
            if y_last > ph * th.booktabs_footer_y_ratio and (y_last - y_prev) > edge_gap:
                trimmed.pop()
            else:
                break
        if len(trimmed) < 2:
            continue
        if len(trimmed) < 4:
            refined_groups.append(trimmed)
            continue
        cur: list[tuple[float, float, float, float]] = [trimmed[0]]
        for idx in range(1, len(trimmed)):
            prev_r, nxt_r = trimmed[idx - 1], trimmed[idx]
            if len(cur) >= 3:
                by0, by1 = 0.5 * (prev_r[1] + prev_r[3]), 0.5 * (nxt_r[1] + nxt_r[3])
                between = [w for w in words if by0 < 0.5 * (w[1] + w[3]) < by1]
                first_txt = " ".join(w[6] for w in sorted(between, key=lambda x: (x[4], x[0]))[:4]).lower()
                is_caption = first_txt.startswith(("table", "supplementary table", "表", "note", "figure"))
                if (not between and (by1 - by0) >= 22.0) or is_caption:
                    refined_groups.append(cur)
                    cur = [nxt_r]
                    continue
            cur.append(nxt_r)
        if len(cur) >= 2:
            refined_groups.append(cur)

    tables: list[tuple[tuple[float, float, float, float], str]] = []
    for grp in refined_groups:
        tx0 = min(h[0] for h in grp) - 4.0
        tx1 = max(h[2] for h in grp) + 4.0
        ty0 = grp[0][1] - 1.0
        ty1 = grp[-1][3] + 1.0
        # Guard against 2-rule page header/footer frames wrapping full-page 2-column prose!
        if len(grp) == 2:
            if (
                (ty0 < ph * th.booktabs_header_y_ratio and ty1 > ph * th.booktabs_footer_y_ratio)
                or (ty1 - ty0) > ph * th.booktabs_2rule_max_height_ratio
            ):
                continue
        # Use identical center-point inclusion as _pdfium_words_to_blocks exclusion -> zero dropped overhanging words!
        tw = [
            w for w in words
            if tx0 <= 0.5 * (w[0] + w[2]) <= tx1 and ty0 <= 0.5 * (w[1] + w[3]) <= ty1
        ]
        if len(tw) < 4:
            continue
        fszs = sorted(w[5] for w in tw if w[5] > 1.0)
        med_fsz = fszs[len(fszs) // 2] if fszs else 8.0

        # Group words into exact baseline visual lines
        wlines: list[list[Any]] = []
        for w in sorted(tw, key=lambda x: (x[4], x[0])):
            placed = False
            for ln in reversed(wlines[-3:]):
                if abs(w[4] - ln[0]) <= max(2.2, med_fsz * 0.42):
                    ln[1].append(w)
                    placed = True
                    break
            if not placed:
                wlines.append([w[4], [w]])

        # Build intra-cell phrases along each visual line
        intra_gap = max(4.5, med_fsz * 0.72)
        phrases: list[tuple[float, float, float, float, float, str]] = []
        for base_y, ws in wlines:
            ws.sort(key=lambda x: x[0])
            cur_p = [ws[0]]
            for w in ws[1:]:
                if w[0] - cur_p[-1][2] <= intra_gap:
                    cur_p.append(w)
                else:
                    phrases.append((
                        min(k[0] for k in cur_p), min(k[1] for k in cur_p),
                        max(k[2] for k in cur_p), max(k[3] for k in cur_p),
                        base_y, _join_pdf_words(cur_p),
                    ))
                    cur_p = [w]
            phrases.append((
                min(k[0] for k in cur_p), min(k[1] for k in cur_p),
                max(k[2] for k in cur_p), max(k[3] for k in cur_p),
                base_y, _join_pdf_words(cur_p),
            ))

        col_cuts = _find_whitespace_cuts([(p[0], p[2]) for p in phrases], min_gap=max(3.5, med_fsz * 0.45))
        if not col_cuts:
            # Must have at least 2 distinct columns (prevents mistaking decorative boxed prose for a table!)
            continue
        col_bounds = [tx0 - 10.0] + col_cuts + [tx1 + 10.0]
        ncols = len(col_bounds) - 1
        rule_ys = [0.5 * (h[1] + h[3]) for h in grp]

        rows: list[list[str]] = []
        for bi in range(len(rule_ys) - 1):
            by0, by1 = rule_ys[bi], rule_ys[bi + 1]
            bp = [p for p in phrases if by0 <= 0.5 * (p[1] + p[3]) <= by1]
            if not bp:
                continue
            if bi == 0 and len(rule_ys) >= 3:
                row_bands = [(by0, by1)]
            else:
                y_ivs = sorted((p[1], p[3]) for p in bp)
                y_merged: list[list[float]] = [list(y_ivs[0])]
                for a, b in y_ivs[1:]:
                    if a <= y_merged[-1][1] + 0.5:
                        y_merged[-1][1] = max(y_merged[-1][1], b)
                    else:
                        y_merged.append([a, b])
                gaps = [y_merged[i + 1][0] - y_merged[i][1] for i in range(len(y_merged) - 1)]
                row_cuts: list[float] = []
                if gaps:
                    sg = sorted(gaps)
                    min_row_gap = max(2.8, med_fsz * 0.40)
                    best_jump, jump_thresh = 0.0, min_row_gap
                    for gi in range(len(sg) - 1):
                        if sg[gi + 1] - sg[gi] > best_jump and sg[gi + 1] >= med_fsz * 0.50:
                            best_jump = sg[gi + 1] - sg[gi]
                            jump_thresh = 0.5 * (sg[gi] + sg[gi + 1])
                    if best_jump >= 2.0:
                        min_row_gap = jump_thresh
                    for i, g in enumerate(gaps):
                        if g >= min_row_gap:
                            row_cuts.append(0.5 * (y_merged[i][1] + y_merged[i + 1][0]))
                r_bounds = [by0] + row_cuts + [by1]
                row_bands = [(r_bounds[i], r_bounds[i + 1]) for i in range(len(r_bounds) - 1)]

            for ry0, ry1 in row_bands:
                rp = [p for p in bp if ry0 <= 0.5 * (p[1] + p[3]) <= ry1]
                if not rp:
                    continue
                cells: list[list[str]] = [[] for _ in range(ncols)]
                for p in sorted(rp, key=lambda x: (x[4], x[0])):
                    cx = 0.5 * (p[0] + p[2])
                    ci = ncols - 1
                    for k in range(ncols):
                        if col_bounds[k] <= cx <= col_bounds[k + 1]:
                            ci = k
                            break
                    cells[ci].append(p[5])
                row_vals = [" ".join(c).strip() for c in cells]
                if any(row_vals):
                    rows.append(row_vals)

        # Guard against headerless 2-rule 2-column prose snippets (long prose sentences on both sides)
        if len(grp) == 2 and ncols == 2:
            cell_lens = sorted(len(c) for r in rows for c in r if c)
            med_cell_len = cell_lens[len(cell_lens) // 2] if cell_lens else 0
            if med_cell_len > th.booktabs_2rule_2col_max_med_cell_len:
                continue

        non_empty = sum(1 for r in rows for c in r if c)
        if len(rows) >= 2 and ncols >= 2 and non_empty >= 4:
            md = rows_to_markdown_table(rows)
            if md:
                tables.append(((tx0, ty0, tx1, ty1), md))
    return tables


def _pdfium_words_to_blocks(
    words: list[tuple[float, float, float, float, float, float, str, bool]],
    exclude_bboxes: list[tuple[float, float, float, float]],
    pw: float,
) -> list[tuple[float, float, float, float, str]]:
    """Assemble non-table words into spatially localized column-safe paragraph blocks."""
    kept: list[tuple[float, float, float, float, float, float, str, bool]] = []
    for w in words:
        cx = 0.5 * (w[0] + w[2])
        cy = 0.5 * (w[1] + w[3])
        if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in exclude_bboxes):
            continue
        kept.append(w)
    if not kept:
        return []

    fszs = sorted(w[5] for w in kept if w[5] > 1.0)
    med_fsz = fszs[len(fszs) // 2] if fszs else 9.0

    # Group into baseline lines first
    blines: list[list[Any]] = []
    for w in sorted(kept, key=lambda x: (x[4], x[0])):
        placed = False
        for ln in reversed(blines[-4:]):
            if abs(w[4] - ln[0]) <= max(2.4, med_fsz * 0.45):
                ln[1].append(w)
                placed = True
                break
        if not placed:
            blines.append([w[4], [w]])

    # Split horizontal line segments at large column gutters (scaled by each line's own font size!)
    line_segs: list[tuple[float, float, float, float, float, str]] = []
    for _by, ws in blines:
        ws.sort(key=lambda x: x[0])
        line_fsz = max((k[5] for k in ws), default=med_fsz)
        col_split_gap = max(20.0, line_fsz * 2.4)
        cur = [ws[0]]
        for w in ws[1:]:
            if w[0] - cur[-1][2] > col_split_gap:
                line_segs.append((
                    min(k[0] for k in cur), min(k[1] for k in cur),
                    max(k[2] for k in cur), max(k[3] for k in cur),
                    max(k[5] for k in cur), _join_pdf_words(cur),
                ))
                cur = [w]
            else:
                cur.append(w)
        line_segs.append((
            min(k[0] for k in cur), min(k[1] for k in cur),
            max(k[2] for k in cur), max(k[3] for k in cur),
            max(k[5] for k in cur), _join_pdf_words(cur),
        ))

    # Merge vertically contiguous line segments in the same column into paragraph blocks
    line_segs.sort(key=lambda s: (s[1], s[0]))
    blocks: list[dict[str, Any]] = []
    for seg in line_segs:
        sx0, sy0, sx1, sy1, sfsz, stxt = seg
        merged = False
        for blk in reversed(blocks[-6:]):
            dy = sy0 - blk["y1"]
            if -2.0 <= dy <= max(9.5, max(blk["fsz"], sfsz) * 1.45):
                ov_x = min(sx1, blk["x1"]) - max(sx0, blk["x0"])
                same_col = (ov_x > 0.0) or (abs(sx0 - blk["x0"]) <= 24.0)
                # Keep wide spanning headers separate from narrow 2-column paragraphs
                width_compat = not (
                    (blk["x1"] - blk["x0"] >= pw * 0.55 and (sx1 - sx0) < pw * 0.42 and sx0 > pw * 0.45)
                    or ((sx1 - sx0) >= pw * 0.55 and (blk["x1"] - blk["x0"]) < pw * 0.42)
                )
                if same_col and width_compat:
                    blk["x0"] = min(blk["x0"], sx0)
                    blk["y0"] = min(blk["y0"], sy0)
                    blk["x1"] = max(blk["x1"], sx1)
                    blk["y1"] = max(blk["y1"], sy1)
                    blk["lines"].append(stxt)
                    merged = True
                    break
        if not merged:
            blocks.append({"x0": sx0, "y0": sy0, "x1": sx1, "y1": sy1, "fsz": sfsz, "lines": [stxt]})

    return [(b["x0"], b["y0"], b["x1"], b["y1"], "\n".join(b["lines"])) for b in blocks]


def _resize_pil_if_needed(pil_im: Image.Image, max_dim: int | None) -> Image.Image:
    if not max_dim or max_dim <= 0:
        return pil_im
    w, h = pil_im.size
    m = max(w, h)
    if m <= max_dim:
        return pil_im
    scale = float(max_dim) / float(m)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    return pil_im.resize((nw, nh), resample=resample)


def _encode_pil_png_fast(pil_im: Image.Image, max_dim: int | None = None) -> tuple[bytes, int, int]:
    work = _resize_pil_if_needed(pil_im, max_dim)
    if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
        rgba = work.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    elif work.mode != "RGB":
        rgb = work.convert("RGB")
    else:
        rgb = work
    buf = io.BytesIO()
    rgb.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), rgb.width, rgb.height


def _union_rect_area(
    rects: list[tuple[float, float, float, float]], pw: float, ph: float
) -> float:
    """Exact 2D rectangle-union area (clipped to [0..pw] x [0..ph]), with O(N) grid fallback for >256 tiles."""
    valid = [
        (max(0.0, r[0]), max(0.0, r[1]), min(pw, r[2]), min(ph, r[3]))
        for r in rects
        if min(pw, r[2]) > max(0.0, r[0]) and min(ph, r[3]) > max(0.0, r[1])
    ]
    if not valid:
        return 0.0
    if len(valid) == 1:
        r = valid[0]
        return (r[2] - r[0]) * (r[3] - r[1])
    if len(valid) > 256:
        # Guard against thousands of tiled strips: fast 64x64 coverage grid
        g = 64
        mask = np.zeros((g, g), dtype=np.bool_)
        inv_w = g / max(1.0, pw)
        inv_h = g / max(1.0, ph)
        for x0, y0, x1, y1 in valid:
            gx0 = max(0, min(g - 1, int(x0 * inv_w)))
            gx1 = max(gx0 + 1, min(g, int(np.ceil(x1 * inv_w))))
            gy0 = max(0, min(g - 1, int(y0 * inv_h)))
            gy1 = max(gy0 + 1, min(g, int(np.ceil(y1 * inv_h))))
            mask[gy0:gy1, gx0:gx1] = True
        return float(mask.mean()) * pw * ph

    xs = sorted({r[0] for r in valid} | {r[2] for r in valid})
    total = 0.0
    for i in range(len(xs) - 1):
        dx = xs[i + 1] - xs[i]
        if dx <= 1e-6:
            continue
        xm = 0.5 * (xs[i] + xs[i + 1])
        ys = sorted((r[1], r[3]) for r in valid if r[0] <= xm <= r[2])
        if not ys:
            continue
        cur_y0, cur_y1 = ys[0]
        covered_y = 0.0
        for y0, y1 in ys[1:]:
            if y0 <= cur_y1:
                if y1 > cur_y1:
                    cur_y1 = y1
            else:
                covered_y += cur_y1 - cur_y0
                cur_y0, cur_y1 = y0, y1
        covered_y += cur_y1 - cur_y0
        total += dx * covered_y
    return total


def _compute_visual_priority(
    width: int, height: int, page_area_ratio: float, source_kind: str
) -> float:
    pixels = max(1, int(width) * int(height))
    res_term = min(1.0, pixels / 1_500_000.0)
    area_term = max(0.0, min(1.0, float(page_area_ratio)))
    bonus = 0.15 if source_kind == "vector_chart" else 0.0
    ar = max(width, height) / max(1.0, float(min(width, height)))
    penalty = -0.25 if ar > 5.0 else 0.0
    return round(max(0.0, 0.7 * area_term + 0.3 * res_term + bonus + penalty), 4)


def _register_candidate_visual(
    res: NativeParseResult,
    img_obj: ExtractedImage,
    live_indices: list[int],
    cap: int,
) -> tuple[int, bool]:
    """Append visual to images_to_route while bounding live PNG bytes to `cap` via priority eviction.

    Evicted items keep metadata & content_flow index (with data=b"" and omitted_reason="candidate_pool_budget")
    so router.py emits exact in-place omission placeholders without index shift.
    Returns (img_idx, did_evict).
    """
    img_idx = len(res.images_to_route)
    res.images_to_route.append(img_obj)
    if cap <= 0:
        img_obj.data = b""
        img_obj.omitted_reason = "candidate_pool_budget"
        return img_idx, True
    if len(live_indices) < cap:
        live_indices.append(img_idx)
        return img_idx, False
    # Find lowest-priority live item (tie-break: evict later-appearing item first)
    worst_pos = 0
    worst_key = (res.images_to_route[live_indices[0]].priority_score, -live_indices[0])
    for pos in range(1, len(live_indices)):
        idx = live_indices[pos]
        key = (res.images_to_route[idx].priority_score, -idx)
        if key < worst_key:
            worst_key = key
            worst_pos = pos
    worst_idx = live_indices[worst_pos]
    if img_obj.priority_score > res.images_to_route[worst_idx].priority_score:
        res.images_to_route[worst_idx].data = b""
        res.images_to_route[worst_idx].omitted_reason = "candidate_pool_budget"
        live_indices[worst_pos] = img_idx
    else:
        img_obj.data = b""
        img_obj.omitted_reason = "candidate_pool_budget"
    return img_idx, True


def _text_quality_from_str(raw_text: str) -> tuple[float, int, int]:
    """Return (gib_ratio, good_chars, bad_chars) from an extracted Python text string."""
    cleaned = "".join(ch for ch in raw_text if not ch.isspace())
    if not cleaned:
        return 0.0, 0, 0
    bad = 0
    for ch in cleaned:
        cp = ord(ch)
        if ch == "\ufffd" or (0xE000 <= cp <= 0xF8FF) or (cp < 0x20):
            bad += 1
    good = len(cleaned) - bad
    return bad / len(cleaned), good, bad


def _pdfium_text_quality(tp: Any, raw_text: str) -> tuple[float, int, int]:
    """Return (gib_ratio, good_chars, bad_chars) including PDFium unmapped-CMap glyphs (u==0)."""
    gib_raw, raw_good, raw_bad = _text_quality_from_str(raw_text)
    n = pdfium_c.FPDFText_CountChars(tp.raw)
    if n <= 0:
        if raw_good + raw_bad > 0:
            return gib_raw, raw_good, raw_bad
        return 0.0, 0, 0
    get_uni = pdfium_c.FPDFText_GetUnicode
    raw_tp = tp.raw
    bad = 0
    good = 0
    i = 0
    while i < n:
        u = get_uni(raw_tp, i)
        if u in (9, 10, 13, 32, 0xFFFE):
            i += 1
            continue
        if 0xD800 <= u <= 0xDBFF:
            u2 = get_uni(raw_tp, i + 1) if (i + 1) < n else 0
            if 0xDC00 <= u2 <= 0xDFFF:
                good += 1
                i += 2
                continue
            bad += 1
            i += 1
            continue
        if u == 0 or u == 0xFFFD or (0xDC00 <= u <= 0xDFFF) or (0xE000 <= u <= 0xF8FF) or u < 32:
            bad += 1
        else:
            good += 1
        i += 1
    tot = good + bad
    if tot == 0:
        if raw_good + raw_bad > 0:
            return gib_raw, raw_good, raw_bad
        return 0.0, 0, 0
    gib_tp = bad / tot
    gib = max(gib_raw, gib_tp) if (raw_good + raw_bad > 0) else gib_tp
    return gib, good, bad


def _pdfium_gibberish_ratio(tp: Any, raw_text: str) -> float:
    """Backward-compatible gibberish ratio wrapper (returns 1.0 when textpage has zero non-space glyphs)."""
    gib, good, bad = _pdfium_text_quality(tp, raw_text)
    if good + bad == 0:
        return 1.0
    return gib


def _close_pdfium_bitmap_safe(bm: Any) -> None:
    """Deterministically close a PDFium PdfBitmap inside _PDFIUM_LOCK after pixel copy completes.

    pypdfium2 >= 5.14 warns on closing foreign (PDFium-allocated) bitmaps returned by
    PdfImage.get_bitmap() to guard against dangling zero-copy `to_pil()` views. All callers
    here copy pixel data out and drop the view before closing, so disabling `warn_on_close`
    (including across test wrappers exposing `_inner`) keeps FPDFBitmap_Destroy deterministic
    inside _PDFIUM_LOCK with zero use-after-free and zero spurious warnings.
    """
    if bm is None:
        return
    target = bm
    for _ in range(4):
        if hasattr(target, "warn_on_close"):
            try:
                target.warn_on_close = False
            except Exception:
                pass
        inner = getattr(target, "_inner", None)
        if inner is None or inner is target:
            break
        target = inner
    bm.close()


def _pdfium_image_fast_sig(
    obj: Any, px_w: int, px_h: int, norm_rect: tuple[float, float, float, float]
) -> tuple[Any, ...] | None:
    """Compute lightweight signature for full-page background images to detect repeated PPT slide templates."""
    get_raw = getattr(pdfium_c, "FPDFImageObj_GetImageDataRaw", None)
    if get_raw is not None:
        try:
            n = int(get_raw(obj.raw, None, 0))
            if 0 < n <= 32 * 1024 * 1024:
                buf = (ctypes.c_ubyte * n)()
                got = int(get_raw(obj.raw, buf, n))
                if got > 0:
                    raw_b = bytes(memoryview(buf)[:got])
                    h = hashlib.sha256()
                    h.update(got.to_bytes(8, "little"))
                    if got <= 8192:
                        h.update(raw_b)
                    else:
                        h.update(raw_b[:4096])
                        mid = got // 2
                        h.update(raw_b[mid - 2048 : mid + 2048])
                        h.update(raw_b[-4096:])
                    return (px_w, px_h, norm_rect, h.hexdigest()[:16])
        except Exception:
            pass
    bm = None
    raw_pil = None
    try:
        bm = obj.get_bitmap()
        raw_pil = bm.to_pil()
        thumb = raw_pil.convert("RGB").resize((32, 32))
        digest = hashlib.sha256(thumb.tobytes()).hexdigest()[:16]
        return (px_w, px_h, norm_rect, digest)
    except Exception:
        return None
    finally:
        raw_pil = None
        if bm is not None:
            _close_pdfium_bitmap_safe(bm)


def _classify_pdf_page(
    *,
    text_chars: int,
    good_chars: int,
    bad_chars: int,
    gib: float,
    total_img_cov: float,
    dropped_img_cov: float,
    has_any_img: bool,
    paths_cnt: int,
    total_path_segments: int,
    shading_cnt: int,
    invisible_text_ratio: float,
    vector_overflow: bool,
    th: RouterThresholds,
) -> str:
    """Classify a PDF page into 'blank_page' | 'native_pdf' | 'native_pdf_sparse' | 'rendered_scan_page'."""
    # 1. Broken CMap / garbled glyphs / invisible OCR text layer -> MUST rasterize
    if bad_chars > 0 and (good_chars == 0 or gib >= th.pdf_max_gibberish_ratio):
        return "rendered_scan_page"
    if invisible_text_ratio >= 0.5:
        return "rendered_scan_page"

    # 2. Truly blank page (zero text, zero unmapped glyphs, no images/shadings, negligible paths)
    if (
        text_chars == 0
        and good_chars == 0
        and bad_chars == 0
        and not has_any_img
        and total_img_cov <= 0.001
        and paths_cnt <= th.pdf_blank_max_paths
        and total_path_segments <= max(32, th.pdf_blank_max_paths * 6)
        and shading_cnt == 0
        and not vector_overflow
    ):
        return "blank_page"

    # 3. Tiled scan strips dropped by min_w/min_h guard -> MUST rasterize
    if dropped_img_cov >= th.pdf_dropped_img_fallback_cov:
        return "rendered_scan_page"

    # 4. Full-page raster coverage (non-template) -> rasterize
    if total_img_cov >= th.pdf_max_full_image_coverage:
        return "rendered_scan_page"

    # 5. Standard dense digital page
    if text_chars >= th.pdf_min_text_chars and gib < th.pdf_max_gibberish_ratio:
        if vector_overflow and text_chars < max(250, th.pdf_min_text_chars * 3):
            return "rendered_scan_page"
        return "native_pdf"

    # 6. Sparse pure-digital page (e.g., cover/divider/short slide: low img cov, low vector paths & segments)
    if (
        text_chars >= 1
        and gib < th.pdf_max_gibberish_ratio
        and total_img_cov < th.pdf_sparse_max_img_cov
        and dropped_img_cov < th.pdf_sparse_max_img_cov
        and paths_cnt <= th.pdf_sparse_max_paths
        and total_path_segments <= th.pdf_sparse_max_path_segments
        and shading_cnt == 0
        and not vector_overflow
    ):
        return "native_pdf_sparse"

    # 7. Vector-outline fonts, vector-only diagrams, low-text scans -> rasterize
    return "rendered_scan_page"


def _box_ioa(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    return ((ix1 - ix0) * (iy1 - iy0)) / area_a


def _detect_vector_chart_regions(
    vec_prims: list[tuple[float, float, float, float, int]],
    table_bboxes: list[tuple[float, float, float, float]],
    img_bboxes: list[tuple[float, float, float, float]],
    pw: float,
    ph: float,
    th: RouterThresholds,
) -> list[tuple[float, float, float, float]]:
    """Detect non-table dense vector chart regions on digital PDF pages for selective cropped rendering."""
    if th.pdf_max_vector_charts_per_page <= 0 or len(vec_prims) < th.pdf_vector_chart_min_paths:
        return []

    filtered: list[tuple[float, float, float, float, int]] = []
    for x0, y0, x1, y1, nseg in vec_prims:
        cx = 0.5 * (x0 + x1)
        cy = 0.5 * (y0 + y1)
        if any(tb[0] - 6.0 <= cx <= tb[2] + 6.0 and tb[1] - 6.0 <= cy <= tb[3] + 6.0 for tb in table_bboxes):
            continue
        if any(ib[0] - 4.0 <= cx <= ib[2] + 4.0 and ib[1] - 4.0 <= cy <= ib[3] + 4.0 for ib in img_bboxes):
            continue
        filtered.append((x0, y0, x1, y1, nseg))

    if len(filtered) < th.pdf_vector_chart_min_paths:
        return []

    # Cap primitive list size for O(1) clustering speed on dense plots while keeping true path/segment weights
    scale_weight = 1.0
    if len(filtered) > 1200:
        step = len(filtered) / 1200.0
        sampled = [filtered[int(i * step)] for i in range(1200)]
        scale_weight = step
        work = sampled
    else:
        work = filtered

    pad_x = max(14.0, pw * 0.025)
    pad_y = max(14.0, ph * 0.025)

    # Iterative proximity bbox clustering
    clusters: list[list[float]] = []  # [x0, y0, x1, y1, paths_est, segs_est, rich_est]
    for x0, y0, x1, y1, nseg in sorted(work, key=lambda p: (p[1], p[0])):
        is_rich = 1.0 if ((y1 - y0) > 4.5 or nseg >= 3) else 0.0
        merged_idx = -1
        for ci, cl in enumerate(clusters):
            if (
                x0 <= cl[2] + pad_x
                and x1 >= cl[0] - pad_x
                and y0 <= cl[3] + pad_y
                and y1 >= cl[1] - pad_y
            ):
                cl[0] = min(cl[0], x0)
                cl[1] = min(cl[1], y0)
                cl[2] = max(cl[2], x1)
                cl[3] = max(cl[3], y1)
                cl[4] += scale_weight
                cl[5] += max(1, nseg) * scale_weight
                cl[6] += is_rich * scale_weight
                merged_idx = ci
                break
        if merged_idx < 0:
            clusters.append([x0, y0, x1, y1, scale_weight, max(1, nseg) * scale_weight, is_rich * scale_weight])

    # Merge any clusters that grew into proximity with each other
    changed = True
    while changed and len(clusters) > 1:
        changed = False
        new_clusters: list[list[float]] = []
        for cl in clusters:
            hit = False
            for nc in new_clusters:
                if (
                    cl[0] <= nc[2] + pad_x
                    and cl[2] >= nc[0] - pad_x
                    and cl[1] <= nc[3] + pad_y
                    and cl[3] >= nc[1] - pad_y
                ):
                    nc[0] = min(nc[0], cl[0])
                    nc[1] = min(nc[1], cl[1])
                    nc[2] = max(nc[2], cl[2])
                    nc[3] = max(nc[3], cl[3])
                    nc[4] += cl[4]
                    nc[5] += cl[5]
                    nc[6] += cl[6]
                    hit = True
                    changed = True
                    break
            if not hit:
                new_clusters.append(cl)
        clusters = new_clusters

    page_area = max(1.0, pw * ph)
    accepted: list[tuple[float, tuple[float, float, float, float]]] = []
    for cl in clusters:
        bx0, by0, bx1, by1, n_paths, n_segs, n_rich = cl
        if n_paths < th.pdf_vector_chart_min_paths or n_segs < th.pdf_vector_chart_min_segments:
            continue
        cw = bx1 - bx0
        ch = by1 - by0
        if cw < pw * 0.20 or ch < ph * 0.10:
            continue
        area_ratio = (cw * ch) / page_area
        if area_ratio < th.pdf_vector_chart_min_area_ratio:
            continue
        if area_ratio > 0.88 and n_rich < 40:
            continue
        # Anti-false-positive guard: reject clusters made solely of thin horizontal underlines/rules
        if n_rich < max(3.0, n_paths * 0.20):
            continue
        raw_box = (bx0, by0, bx1, by1)
        if any(_box_ioa(raw_box, tb) >= 0.50 for tb in table_bboxes):
            continue
        if any(_box_ioa(raw_box, ib) >= 0.50 for ib in img_bboxes):
            continue
        crop_pad = 12.0
        padded = (
            max(0.0, bx0 - crop_pad),
            max(0.0, by0 - crop_pad),
            min(pw, bx1 + crop_pad),
            min(ph, by1 + crop_pad),
        )
        accepted.append((area_ratio, padded))

    accepted.sort(key=lambda x: x[0], reverse=True)
    return [b for _, b in accepted[: th.pdf_max_vector_charts_per_page]]


def _estimate_spatial_text_chars(
    hdr_line: str, spatial_elems: list[tuple[float, float, int, Any, float]]
) -> int:
    total = len(hdr_line)
    for _y, _x, ekind, epayload, _x1 in spatial_elems:
        if ekind in (0, 1):
            total += len(str(epayload)) + 2
    return total


def _resolve_pdf_deadline(
    t_parse0: float, th: RouterThresholds, deadline_mono: float | None
) -> tuple[float | None, float | None]:
    """Return (effective_deadline_mono, displayed_budget_seconds)."""
    own_deadline = (t_parse0 + th.pdf_max_parse_s) if th.pdf_max_parse_s > 0 else None
    if deadline_mono is not None and own_deadline is not None:
        if deadline_mono < own_deadline:
            return deadline_mono, round(max(0.1, deadline_mono - t_parse0), 1)
        return own_deadline, th.pdf_max_parse_s
    if deadline_mono is not None:
        return deadline_mono, round(max(0.1, deadline_mono - t_parse0), 1)
    if own_deadline is not None:
        return own_deadline, th.pdf_max_parse_s
    return None, None


def _acquire_pdfium_with_deadline(eff_deadline: float | None) -> bool:
    """Acquire _PDFIUM_LOCK respecting optional monotonic deadline."""
    if eff_deadline is None:
        return _PDFIUM_LOCK.acquire()
    rem = eff_deadline - time.monotonic()
    if rem <= 0.0:
        return False
    return _PDFIUM_LOCK.acquire(timeout=rem)


def _parse_pdf_pypdfium2(
    data: bytes,
    filename: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None = None,
) -> NativeParseResult:
    """Full-parity permissive-license (Apache-2.0 / BSD-3-Clause) PDF backend powered by Google PDFium.

    Uses a strict FIFO fair gate (`_PDFIUM_LOCK`) with bounded per-chunk lock holds and immediate
    per-chunk PNG encoding + PIL disposal to guarantee concurrency fairness and <= 2G RSS safety.
    """
    if pdfium is None or pdfium_c is None:
        raise RuntimeError("pypdfium2 is not installed; install pypdfium2 or choose another pdf_backend.")

    t_parse0 = time.monotonic()
    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    eff_page_limit, page_limit_kind = th.effective_pdf_page_limit()
    eff_deadline, disp_budget_s = _resolve_pdf_deadline(t_parse0, th, deadline_mono)

    obj_text_type = getattr(pdfium_c, "FPDF_PAGEOBJ_TEXT", 1)
    obj_path_type = getattr(pdfium_c, "FPDF_PAGEOBJ_PATH", 2)
    obj_img_type = getattr(pdfium_c, "FPDF_PAGEOBJ_IMAGE", 3)
    obj_shading_type = getattr(pdfium_c, "FPDF_PAGEOBJ_SHADING", 4)
    text_rm_invisible = getattr(pdfium_c, "FPDF_TEXTRENDERMODE_INVISIBLE", 3)
    get_text_rm = getattr(pdfium_c, "FPDFTextObj_GetTextRenderMode", None)

    total_pages = 0
    limit = 0
    next_p_idx = 0
    emitted_md_chars = 0
    pages_inspected = 0
    pages_emitted = 0
    last_processed_page = 0
    digital_pages = 0
    sparse_digital_pages = 0
    blank_pages = 0
    scanned_pages_rendered = 0
    scanned_pages_skipped_nums: list[int] = []
    pending_skipped_scan_span: list[int] = []
    vector_charts_rendered = 0
    template_bg_pages = 0
    total_visual_candidates = 0
    candidate_images_evicted = 0
    seen_hashes: set[str] = set()
    live_candidate_indices: list[int] = []
    full_bg_sig_pages: dict[tuple[Any, ...], set[int]] = {}
    template_bg_sigs: set[tuple[Any, ...]] = set()
    stop_reason: str | None = None
    wall_timeout_hit = False
    page1_char_truncated = False

    def _flush_skipped_scan_span() -> None:
        if not pending_skipped_scan_span:
            return
        p_start, p_end = pending_skipped_scan_span[0], pending_skipped_scan_span[-1]
        span_len = len(pending_skipped_scan_span)
        span_str = _format_page_range_span(p_start, p_end)
        notice = (
            f"> [省略扫描/图像页：{span_str}（共 {span_len} 页），"
            f"超出单次扫描页渲染上限（{th.pdf_max_render_pages} 页）未读入]"
        )
        res.markdown_sections.append(notice)
        res.content_flow.append({"type": "text", "text": notice, "page_num": p_start})
        pending_skipped_scan_span.clear()

    while True:
        if eff_deadline is not None and time.monotonic() >= eff_deadline:
            stop_reason = "pdf_max_parse_s"
            wall_timeout_hit = True
            break

        chunk_raw_pages: list[dict[str, Any]] = []
        chunk_hit_deadline = False

        # Phase 1 (bounded FIFO chunk under _PDFIUM_LOCK): call PDFium C-API only and deterministically
        # close every PdfBitmap / PdfTextPage / PdfPage / PdfDocument BEFORE releasing the lock.
        if not _acquire_pdfium_with_deadline(eff_deadline):
            stop_reason = "pdf_max_parse_s"
            wall_timeout_hit = True
            break
        try:
            chunk_t0 = time.monotonic()
            pdf = pdfium.PdfDocument(data)
            try:
                if total_pages == 0:
                    total_pages = len(pdf)
                    limit = min(total_pages, eff_page_limit)
                if total_pages == 0 or next_p_idx >= limit:
                    break

                chunk_end = min(limit, next_p_idx + th.pdf_lock_chunk_pages)
                inspected: list[dict[str, Any]] = []
                scans_in_chunk = 0
                raw_pixels_in_chunk = 0
                fill_c = ctypes.c_int()
                stroke_c = ctypes.c_int()

                # Sub-pass A1: lightweight page inspection across the chunk (also detects repeated PPT template bgs)
                for p_idx in range(next_p_idx, chunk_end):
                    if inspected and (
                        (time.monotonic() - chunk_t0) >= (_CHUNK_MAX_HOLD_S * 0.75)
                        or (eff_deadline is not None and time.monotonic() >= eff_deadline)
                    ):
                        if eff_deadline is not None and time.monotonic() >= eff_deadline:
                            chunk_hit_deadline = True
                        break
                    page = pdf[p_idx]
                    tp = None
                    try:
                        page_num = p_idx + 1
                        pw_f, ph_f = page.get_size()
                        pw = max(1.0, float(pw_f))
                        ph = max(1.0, float(ph_f))
                        page_area = pw * ph
                        rot = int(page.get_rotation() or 0)
                        try:
                            mb = page.get_bbox()
                            ox, oy = float(mb[0]), float(mb[1])
                        except Exception:
                            ox, oy = 0.0, 0.0

                        tp = page.get_textpage()
                        raw_text = (tp.get_text_bounded() or "").strip()
                        text_chars = len("".join(raw_text.split()))
                        gib, good_chars, bad_chars = _pdfium_text_quality(tp, raw_text)

                        hlines: list[tuple[float, float, float, float]] = []
                        vlines: list[tuple[float, float, float, float]] = []
                        vec_prims: list[tuple[float, float, float, float, int]] = []
                        img_metas: list[dict[str, Any]] = []
                        paths_cnt = 0
                        total_path_segments = 0
                        shading_cnt = 0
                        text_obj_total = 0
                        text_obj_invisible = 0
                        vector_overflow = False
                        img_ordinal = 0

                        for obj in page.get_objects(max_depth=5):
                            otype = obj.type
                            if otype == obj_text_type:
                                if get_text_rm is not None:
                                    try:
                                        rm = int(get_text_rm(obj.raw))
                                        if rm >= 0:
                                            text_obj_total += 1
                                            if rm == text_rm_invisible:
                                                text_obj_invisible += 1
                                    except Exception:
                                        pass
                            elif otype == obj_img_type:
                                cur_ord = img_ordinal
                                img_ordinal += 1
                                try:
                                    bl, bb, br, bt = obj.get_bounds()
                                except Exception:
                                    continue
                                x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, pw, ph, rot)
                                cx0, cy0 = max(0.0, x0), max(0.0, y0)
                                cx1, cy1 = min(pw, x1), min(ph, y1)
                                if cx1 > cx0 and cy1 > cy0:
                                    try:
                                        px_w, px_h = obj.get_px_size()
                                    except Exception:
                                        px_w, px_h = 0, 0
                                    cov = ((cx1 - cx0) * (cy1 - cy0)) / page_area
                                    img_metas.append({
                                        "ord": cur_ord,
                                        "rect": (cx0, cy0, cx1, cy1),
                                        "px_w": int(px_w),
                                        "px_h": int(px_h),
                                        "cov": cov,
                                        "bg_sig": None,
                                        "obj_ref": obj if (total_pages < 3) else None,
                                    })
                            elif otype == obj_shading_type:
                                shading_cnt += 1
                            elif otype == obj_path_type:
                                paths_cnt += 1
                                if paths_cnt > th.pdf_max_paths_per_page:
                                    vector_overflow = True
                                    continue
                                try:
                                    nseg = int(pdfium_c.FPDFPath_CountSegments(obj.raw))
                                except Exception:
                                    nseg = 2
                                total_path_segments += max(1, nseg)
                                try:
                                    bl, bb, br, bt = obj.get_bounds()
                                except Exception:
                                    continue
                                x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, pw, ph, rot)
                                cx0, cy0 = max(0.0, x0), max(0.0, y0)
                                cx1, cy1 = min(pw, x1), min(ph, y1)
                                bw = x1 - x0
                                bh = y1 - y0
                                if bh <= 4.5 and bw >= 20.0:
                                    hlines.append((x0, y0, x1, y1))
                                elif bw <= 4.5 and bh >= 12.0:
                                    vlines.append((x0, y0, x1, y1))
                                elif bw >= 20.0 and bh >= 10.0 and nseg in (4, 5):
                                    if pdfium_c.FPDFPath_GetDrawMode(obj.raw, ctypes.byref(fill_c), ctypes.byref(stroke_c)):
                                        if stroke_c.value != 0:
                                            hlines.append((x0, y0, x1, y0))
                                            hlines.append((x0, y1, x1, y1))
                                            vlines.append((x0, y0, x0, y1))
                                            vlines.append((x1, y0, x1, y1))
                                if cx1 > cx0 and cy1 > cy0:
                                    cbw = cx1 - cx0
                                    cbh = cy1 - cy0
                                    is_page_frame = cbw >= pw * 0.90 and cbh >= ph * 0.90 and nseg <= 6
                                    is_wide_rule = cbh <= 2.5 and cbw >= pw * 0.65 and nseg <= 2
                                    if not is_page_frame and not is_wide_rule:
                                        vec_prims.append((cx0, cy0, cx1, cy1, max(1, nseg)))

                        invisible_text_ratio = (text_obj_invisible / text_obj_total) if text_obj_total > 0 else 0.0

                        # Compute fast background signature ONLY for full-page images on visible-text pages in >=3p docs
                        if (
                            total_pages >= 3
                            and good_chars >= 1
                            and gib < th.pdf_max_gibberish_ratio
                            and invisible_text_ratio < 0.5
                            and any(m["cov"] >= th.pdf_max_full_image_coverage for m in img_metas)
                        ):
                            target_ords = {m["ord"] for m in img_metas if m["cov"] >= th.pdf_max_full_image_coverage}
                            meta_by_ord = {m["ord"]: m for m in img_metas}
                            cur_ord = 0
                            for obj in page.get_objects(max_depth=5):
                                if obj.type != obj_img_type:
                                    continue
                                if cur_ord in target_ords:
                                    m = meta_by_ord[cur_ord]
                                    rx0, ry0, rx1, ry1 = m["rect"]
                                    nrect = (round(rx0 / pw, 2), round(ry0 / ph, 2), round(rx1 / pw, 2), round(ry1 / ph, 2))
                                    sig = _pdfium_image_fast_sig(obj, m["px_w"], m["px_h"], nrect)
                                    m["bg_sig"] = sig
                                    if sig is not None:
                                        pset = full_bg_sig_pages.setdefault(sig, set())
                                        pset.add(p_idx)
                                        if len(pset) >= 2:
                                            template_bg_sigs.add(sig)
                                cur_ord += 1

                        # Extract words while textpage is already open if page has usable visible text
                        words: list[tuple[float, float, float, float, float, float, str, bool]] = []
                        if good_chars >= 1 and gib < th.pdf_max_gibberish_ratio and invisible_text_ratio < 0.5:
                            words = _pdfium_extract_page_words(tp, ox, oy, pw, ph, rot)

                        # Single-pass fast path for <3p docs (no template-bg lookahead needed)
                        inline_pil_imgs: list[tuple[Image.Image, tuple[float, float, float, float]]] | None = None
                        inline_scan_im: Image.Image | None = None
                        inline_route: str | None = None
                        inline_render_err: str | None = None

                        if total_pages < 3:
                            all_rects = [m["rect"] for m in img_metas]
                            dropped_rects = [
                                m["rect"] for m in img_metas
                                if m["px_w"] < th.native_embed_min_w or m["px_h"] < th.native_embed_min_h
                            ]
                            total_img_cov = min(1.0, _union_rect_area(all_rects, pw, ph) / page_area)
                            dropped_img_cov = min(1.0, _union_rect_area(dropped_rects, pw, ph) / page_area)
                            inline_route = _classify_pdf_page(
                                text_chars=text_chars,
                                good_chars=good_chars,
                                bad_chars=bad_chars,
                                gib=gib,
                                total_img_cov=total_img_cov,
                                dropped_img_cov=dropped_img_cov,
                                has_any_img=bool(img_metas),
                                paths_cnt=paths_cnt,
                                total_path_segments=total_path_segments,
                                shading_cnt=shading_cnt,
                                invisible_text_ratio=invisible_text_ratio,
                                vector_overflow=vector_overflow,
                                th=th,
                            )
                            if inline_route in ("native_pdf", "native_pdf_sparse"):
                                inline_pil_imgs = []
                                for m in img_metas:
                                    if m["px_w"] < th.native_embed_min_w or m["px_h"] < th.native_embed_min_h:
                                        continue
                                    obj_ref = m["obj_ref"]
                                    if obj_ref is None:
                                        continue
                                    bm = None
                                    raw_pil = None
                                    try:
                                        bm = obj_ref.get_bitmap()
                                        raw_pil = bm.to_pil()
                                        pil_copy = raw_pil.copy()
                                    except Exception:
                                        continue
                                    finally:
                                        raw_pil = None
                                        if bm is not None:
                                            _close_pdfium_bitmap_safe(bm)
                                    pil_im = _resize_pil_if_needed(pil_copy, th.pdf_embed_max_dim)
                                    raw_pixels_in_chunk += pil_im.width * pil_im.height
                                    inline_pil_imgs.append((pil_im, m["rect"]))
                            elif inline_route == "rendered_scan_page":
                                if scanned_pages_rendered + scans_in_chunk >= th.pdf_max_render_pages:
                                    inline_route = "skipped_scan_budget"
                                else:
                                    scale = th.pdf_render_dpi / 72.0
                                    if max(pw, ph) * scale > th.pdf_render_max_dim:
                                        scale = th.pdf_render_max_dim / max(1.0, max(pw, ph))
                                    bm_ren = None
                                    raw_pil = None
                                    try:
                                        bm_ren = page.render(scale=scale)
                                        raw_pil = bm_ren.to_pil()
                                        inline_scan_im = raw_pil.copy()
                                        scans_in_chunk += 1
                                        raw_pixels_in_chunk += inline_scan_im.width * inline_scan_im.height
                                    except Exception as exc:
                                        inline_route = "render_error"
                                        inline_render_err = str(exc)
                                    finally:
                                        raw_pil = None
                                        if bm_ren is not None:
                                            _close_pdfium_bitmap_safe(bm_ren)
                        for m in img_metas:
                            m["obj_ref"] = None

                        inspected.append({
                            "p_idx": p_idx,
                            "page_num": page_num,
                            "pw": pw,
                            "ph": ph,
                            "page_area": page_area,
                            "raw_text": raw_text,
                            "text_chars": text_chars,
                            "good_chars": good_chars,
                            "bad_chars": bad_chars,
                            "gib": gib,
                            "paths_cnt": paths_cnt,
                            "total_path_segments": total_path_segments,
                            "shading_cnt": shading_cnt,
                            "invisible_text_ratio": invisible_text_ratio,
                            "vector_overflow": vector_overflow,
                            "hlines": hlines,
                            "vlines": vlines,
                            "vec_prims": vec_prims,
                            "img_metas": img_metas,
                            "words": words,
                            "inline_route": inline_route,
                            "inline_pil_imgs": inline_pil_imgs,
                            "inline_scan_im": inline_scan_im,
                            "inline_render_err": inline_render_err,
                        })
                    finally:
                        if tp is not None:
                            tp.close()
                        page.close()

                # Sub-pass A2: classify & extract bitmaps/scans for >=3p chunks with template_bg_sigs applied
                for entry in inspected:
                    p_idx = entry["p_idx"]
                    pw = entry["pw"]
                    ph = entry["ph"]
                    page_area = entry["page_area"]

                    if entry["inline_route"] is not None:
                        all_rects = [m["rect"] for m in entry["img_metas"]]
                        entry["route"] = entry["inline_route"]
                        entry["total_img_cov"] = min(1.0, _union_rect_area(all_rects, pw, ph) / page_area)
                        entry["template_bg_filtered"] = False
                        entry["pil_imgs"] = entry["inline_pil_imgs"] or []
                        entry["pil_im"] = entry["inline_scan_im"]
                        entry["error"] = entry["inline_render_err"]
                        chunk_raw_pages.append(entry)
                        next_p_idx = p_idx + 1
                        continue

                    img_metas = entry["img_metas"]
                    kept_metas = [
                        m for m in img_metas
                        if m["bg_sig"] is None or m["bg_sig"] not in template_bg_sigs
                    ]
                    tpl_filtered = len(kept_metas) < len(img_metas)
                    kept_rects = [m["rect"] for m in kept_metas]
                    dropped_rects = [
                        m["rect"] for m in kept_metas
                        if m["px_w"] < th.native_embed_min_w or m["px_h"] < th.native_embed_min_h
                    ]
                    total_img_cov = min(1.0, _union_rect_area(kept_rects, pw, ph) / page_area)
                    dropped_img_cov = min(1.0, _union_rect_area(dropped_rects, pw, ph) / page_area)

                    route = _classify_pdf_page(
                        text_chars=entry["text_chars"],
                        good_chars=entry["good_chars"],
                        bad_chars=entry["bad_chars"],
                        gib=entry["gib"],
                        total_img_cov=total_img_cov,
                        dropped_img_cov=dropped_img_cov,
                        has_any_img=bool(kept_metas),
                        paths_cnt=entry["paths_cnt"],
                        total_path_segments=entry["total_path_segments"],
                        shading_cnt=entry["shading_cnt"],
                        invisible_text_ratio=entry["invisible_text_ratio"],
                        vector_overflow=entry["vector_overflow"],
                        th=th,
                    )

                    entry["route"] = route
                    entry["total_img_cov"] = total_img_cov
                    entry["template_bg_filtered"] = tpl_filtered
                    entry["pil_imgs"] = []
                    entry["pil_im"] = None
                    entry["error"] = None

                    if route == "blank_page":
                        chunk_raw_pages.append(entry)
                        next_p_idx = p_idx + 1
                        continue

                    if route in ("native_pdf", "native_pdf_sparse"):
                        extract_metas = [
                            m for m in kept_metas
                            if m["px_w"] >= th.native_embed_min_w and m["px_h"] >= th.native_embed_min_h
                        ]
                        if extract_metas:
                            est_px = sum(
                                min(m["px_w"], th.pdf_embed_max_dim) * min(m["px_h"], th.pdf_embed_max_dim)
                                for m in extract_metas
                            )
                            if chunk_raw_pages and (
                                (raw_pixels_in_chunk > 0 and raw_pixels_in_chunk + est_px > _CHUNK_MAX_RAW_PIXELS)
                                or (time.monotonic() - chunk_t0) >= _CHUNK_MAX_HOLD_S
                            ):
                                break
                            page = pdf[p_idx]
                            try:
                                target_ords = {m["ord"] for m in extract_metas}
                                meta_by_ord = {m["ord"]: m for m in extract_metas}
                                cur_ord = 0
                                for obj in page.get_objects(max_depth=5):
                                    if obj.type != obj_img_type:
                                        continue
                                    if cur_ord in target_ords:
                                        m = meta_by_ord[cur_ord]
                                        bm = None
                                        raw_pil = None
                                        pil_copy = None
                                        try:
                                            bm = obj.get_bitmap()
                                            raw_pil = bm.to_pil()
                                            pil_copy = raw_pil.copy()
                                        except Exception:
                                            pil_copy = None
                                        finally:
                                            raw_pil = None
                                            if bm is not None:
                                                _close_pdfium_bitmap_safe(bm)
                                        if pil_copy is not None:
                                            pil_im = _resize_pil_if_needed(pil_copy, th.pdf_embed_max_dim)
                                            raw_pixels_in_chunk += pil_im.width * pil_im.height
                                            entry["pil_imgs"].append((pil_im, m["rect"]))
                                    cur_ord += 1
                            finally:
                                page.close()
                        chunk_raw_pages.append(entry)
                        next_p_idx = p_idx + 1
                        continue

                    # route == "rendered_scan_page"
                    if scanned_pages_rendered + scans_in_chunk >= th.pdf_max_render_pages:
                        entry["route"] = "skipped_scan_budget"
                        chunk_raw_pages.append(entry)
                        next_p_idx = p_idx + 1
                        continue

                    if chunk_raw_pages and (
                        scans_in_chunk >= _CHUNK_MAX_SCAN_RENDERS
                        or raw_pixels_in_chunk >= _CHUNK_MAX_RAW_PIXELS
                        or (time.monotonic() - chunk_t0) >= _CHUNK_MAX_HOLD_S
                    ):
                        break

                    if eff_deadline is not None and time.monotonic() >= eff_deadline:
                        chunk_hit_deadline = True
                        break

                    scale = th.pdf_render_dpi / 72.0
                    if max(pw, ph) * scale > th.pdf_render_max_dim:
                        scale = th.pdf_render_max_dim / max(1.0, max(pw, ph))
                    page = pdf[p_idx]
                    bm_ren = None
                    raw_pil = None
                    try:
                        bm_ren = page.render(scale=scale)
                        raw_pil = bm_ren.to_pil()
                        pil_im = raw_pil.copy()
                        entry["pil_im"] = pil_im
                        scans_in_chunk += 1
                        raw_pixels_in_chunk += pil_im.width * pil_im.height
                    except Exception as exc:
                        entry["route"] = "render_error"
                        entry["error"] = str(exc)
                    finally:
                        raw_pil = None
                        if bm_ren is not None:
                            _close_pdfium_bitmap_safe(bm_ren)
                        page.close()
                    chunk_raw_pages.append(entry)
                    next_p_idx = p_idx + 1
            finally:
                pdf.close()
        finally:
            _PDFIUM_LOCK.release()

        if not chunk_raw_pages:
            if chunk_hit_deadline or (eff_deadline is not None and time.monotonic() >= eff_deadline):
                stop_reason = "pdf_max_parse_s"
                wall_timeout_hit = True
            break

        # Phase 2A (lock-free): assemble tables/blocks, check char budget, and detect vector chart crops
        prepared_chunk: list[dict[str, Any]] = []
        pending_vec_crops: list[tuple[int, int, float, float, list[tuple[float, float, float, float]]]] = []
        sim_emitted_chars = emitted_md_chars
        sim_pages_emitted = pages_emitted
        chunk_char_stop = False

        for pdata in chunk_raw_pages:
            route = pdata["route"]
            page_num = pdata["page_num"]
            pw = pdata["pw"]
            ph = pdata["ph"]
            if route in ("native_pdf", "native_pdf_sparse"):
                hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                spatial_elems: list[tuple[float, float, int, Any, float]] = []
                words = pdata["words"]
                hlines = pdata["hlines"]
                vlines = pdata["vlines"]

                extracted_tables: list[tuple[tuple[float, float, float, float], str]] = []
                if len(hlines) >= 2 and words:
                    grid_tbls = _extract_gridded_tables_pdfium(words, hlines, vlines)
                    extracted_tables.extend(grid_tbls)
                    used_boxes = [t[0] for t in grid_tbls]
                    book_tbls = _extract_booktabs_tables_pdfium(words, hlines, used_boxes, pw, ph, th)
                    extracted_tables.extend(book_tbls)

                table_bboxes = [t[0] for t in extracted_tables]
                for t_i, (tbbox, md_t) in enumerate(extracted_tables, 1):
                    tbl_str = f"**表格 {t_i}**\n{md_t}"
                    spatial_elems.append((tbbox[1] + 0.5, tbbox[0], 1, tbl_str, tbbox[2]))

                txt_blocks = _pdfium_words_to_blocks(words, table_bboxes, pw)
                for bx0, by0, bx1, _by1, btxt in txt_blocks:
                    if btxt.strip():
                        spatial_elems.append((by0, bx0, 0, btxt.strip(), bx1))
                if not spatial_elems and pdata["raw_text"]:
                    spatial_elems.append((0.0, 0.0, 0, pdata["raw_text"], pw))

                est_chars = _estimate_spatial_text_chars(hdr_line, spatial_elems)
                if sim_pages_emitted >= 1 and (sim_emitted_chars + est_chars) > th.pdf_max_text_chars:
                    chunk_char_stop = True
                    break

                pdata["hdr_line"] = hdr_line
                pdata["spatial_elems"] = spatial_elems
                pdata["extracted_tables"] = extracted_tables
                pdata["vec_crops"] = []
                pdata["truncate_page1"] = (sim_pages_emitted == 0 and est_chars > th.pdf_max_text_chars)

                img_bboxes = [rect for _im, rect in pdata["pil_imgs"]]
                vec_boxes = _detect_vector_chart_regions(
                    pdata["vec_prims"], table_bboxes, img_bboxes, pw, ph, th
                )
                if vec_boxes:
                    pending_vec_crops.append((len(prepared_chunk), pdata["p_idx"], pw, ph, vec_boxes))

                prepared_chunk.append(pdata)
                sim_emitted_chars += min(est_chars, th.pdf_max_text_chars) if pdata["truncate_page1"] else est_chars
                sim_pages_emitted += 1
                if pdata["truncate_page1"]:
                    chunk_char_stop = True
                    break
            else:
                prepared_chunk.append(pdata)
                if route == "rendered_scan_page":
                    sim_pages_emitted += 1

        # Phase 2B (rare): tiny cropped PDFium render pass ONLY for kept pages with verified vector charts
        if pending_vec_crops and _acquire_pdfium_with_deadline(eff_deadline):
            try:
                pdf_vec = pdfium.PdfDocument(data)
                try:
                    for prep_i, p_idx, pw, ph, vec_boxes in pending_vec_crops:
                        if eff_deadline is not None and time.monotonic() >= eff_deadline:
                            break
                        scale = th.pdf_render_dpi / 72.0
                        if max(pw, ph) * scale > th.pdf_render_max_dim:
                            scale = th.pdf_render_max_dim / max(1.0, max(pw, ph))
                        vpage = pdf_vec[p_idx]
                        bm_v = None
                        raw_pil = None
                        try:
                            bm_v = vpage.render(scale=scale)
                            raw_pil = bm_v.to_pil()
                            full_pil = raw_pil.copy()
                        except Exception:
                            full_pil = None
                        finally:
                            raw_pil = None
                            if bm_v is not None:
                                _close_pdfium_bitmap_safe(bm_v)
                            vpage.close()
                        if full_pil is None:
                            continue
                        rw, rh = full_pil.size
                        sx = rw / max(1.0, pw)
                        sy = rh / max(1.0, ph)
                        crops_out: list[tuple[Image.Image, tuple[float, float, float, float]]] = []
                        for bx0, by0, bx1, by1 in vec_boxes:
                            px0 = max(0, min(rw - 1, int(round(bx0 * sx))))
                            py0 = max(0, min(rh - 1, int(round(by0 * sy))))
                            px1 = max(px0 + 1, min(rw, int(round(bx1 * sx))))
                            py1 = max(py0 + 1, min(rh, int(round(by1 * sy))))
                            if (px1 - px0) >= 140 and (py1 - py0) >= 100:
                                crop_im = _resize_pil_if_needed(
                                    full_pil.crop((px0, py0, px1, py1)).copy(), th.pdf_embed_max_dim
                                )
                                crops_out.append((crop_im, (bx0, by0, bx1, by1)))
                        del full_pil
                        prepared_chunk[prep_i]["vec_crops"] = crops_out
                finally:
                    pdf_vec.close()
            finally:
                _PDFIUM_LOCK.release()

        # Phase 2C (lock-free): encode PNGs, free PIL bitmaps immediately, emit spatial pages & stats
        for pdata in prepared_chunk:
            route = pdata["route"]
            page_num = pdata["page_num"]
            pw = pdata["pw"]
            ph = pdata["ph"]
            page_area = pdata["page_area"]
            text_chars = pdata["text_chars"]
            gib = pdata["gib"]
            total_img_cov = pdata["total_img_cov"]

            if route == "blank_page":
                _flush_skipped_scan_span()
                blank_pages += 1
                pages_inspected += 1
                last_processed_page = page_num
                res.page_stats.append({
                    "page": page_num,
                    "route": "blank_page",
                    "backend": "pypdfium2",
                    "text_chars": 0,
                    "gibberish_ratio": 0.0,
                    "total_img_coverage": 0.0,
                    "drawings": pdata["paths_cnt"],
                })
                continue

            if route == "skipped_scan_budget":
                pages_inspected += 1
                last_processed_page = page_num
                scanned_pages_skipped_nums.append(page_num)
                pending_skipped_scan_span.append(page_num)
                res.page_stats.append({
                    "page": page_num,
                    "route": "skipped_scan_budget",
                    "backend": "pypdfium2",
                    "text_chars": text_chars,
                    "gibberish_ratio": round(gib, 4),
                    "total_img_coverage": round(total_img_cov, 3),
                })
                continue

            if route == "render_error":
                _flush_skipped_scan_span()
                pages_inspected += 1
                last_processed_page = page_num
                res.warnings.append(f"PDF 第 {page_num}/{total_pages} 页渲染失败，已跳过（{pdata['error']}）。")
                res.page_stats.append({
                    "page": page_num,
                    "route": "render_error",
                    "backend": "pypdfium2",
                    "error": pdata["error"],
                })
                continue

            if route in ("native_pdf", "native_pdf_sparse"):
                _flush_skipped_scan_span()
                spatial_elems = pdata["spatial_elems"]
                emb_count = 0
                for pil_im, (cx0, cy0, cx1, cy1) in pdata["pil_imgs"]:
                    nbytes, iw, ih = _encode_pil_png_fast(pil_im, th.pdf_embed_max_dim)
                    if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                        continue
                    ihash = hashlib.sha256(nbytes).hexdigest()
                    if ihash in seen_hashes:
                        continue
                    seen_hashes.add(ihash)
                    emb_count += 1
                    total_visual_candidates += 1
                    bbox_norm = [
                        round(cx0 / pw, 3),
                        round(cy0 / ph, 3),
                        round(cx1 / pw, 3),
                        round(cy1 / ph, 3),
                    ]
                    area_ratio = round(((cx1 - cx0) * (cy1 - cy0)) / page_area, 4)
                    label = f"{filename}#p{page_num}_img{emb_count}"
                    pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                    img_obj = ExtractedImage(
                        data=nbytes,
                        mime="image/png",
                        label=label,
                        width=iw,
                        height=ih,
                        page_num=page_num,
                        is_scanned_page=False,
                        bbox_norm=bbox_norm,
                        position_note=pos_note,
                        source_kind="embedded_image",
                        page_area_ratio=area_ratio,
                        total_pages=total_pages,
                        priority_score=_compute_visual_priority(iw, ih, area_ratio, "embedded_image"),
                    )
                    img_idx, did_evict = _register_candidate_visual(
                        res, img_obj, live_candidate_indices, th.pdf_max_candidate_images
                    )
                    if did_evict:
                        candidate_images_evicted += 1
                    spatial_elems.append((cy0, cx0, 2, (img_idx, label, pos_note, iw, ih), cx1))
                pdata["pil_imgs"].clear()

                vec_count = 0
                for vc_im, (cx0, cy0, cx1, cy1) in pdata["vec_crops"]:
                    nbytes, iw, ih = _encode_pil_png_fast(vc_im, th.pdf_embed_max_dim)
                    ihash = hashlib.sha256(nbytes).hexdigest()
                    if ihash in seen_hashes:
                        continue
                    seen_hashes.add(ihash)
                    vec_count += 1
                    vector_charts_rendered += 1
                    total_visual_candidates += 1
                    bbox_norm = [
                        round(cx0 / pw, 3),
                        round(cy0 / ph, 3),
                        round(cx1 / pw, 3),
                        round(cy1 / ph, 3),
                    ]
                    area_ratio = round(((cx1 - cx0) * (cy1 - cy0)) / page_area, 4)
                    label = f"{filename}#p{page_num}_vec{vec_count}"
                    pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                    img_obj = ExtractedImage(
                        data=nbytes,
                        mime="image/png",
                        label=label,
                        width=iw,
                        height=ih,
                        page_num=page_num,
                        is_scanned_page=False,
                        bbox_norm=bbox_norm,
                        position_note=pos_note,
                        source_kind="vector_chart",
                        page_area_ratio=area_ratio,
                        total_pages=total_pages,
                        priority_score=_compute_visual_priority(iw, ih, area_ratio, "vector_chart"),
                    )
                    img_idx, did_evict = _register_candidate_visual(
                        res, img_obj, live_candidate_indices, th.pdf_max_candidate_images
                    )
                    if did_evict:
                        candidate_images_evicted += 1
                    spatial_elems.append((cy0, cx0, 2, (img_idx, label, pos_note, iw, ih), cx1))
                pdata["vec_crops"].clear()

                max_ch = th.pdf_max_text_chars if pdata["truncate_page1"] else None
                added_chars = _sort_and_emit_spatial_page(
                    pdata["hdr_line"], spatial_elems, pw, res, page_num=page_num, max_text_chars=max_ch
                )
                emitted_md_chars += added_chars
                pages_inspected += 1
                pages_emitted += 1
                last_processed_page = page_num
                if route == "native_pdf_sparse":
                    sparse_digital_pages += 1
                else:
                    digital_pages += 1
                if pdata["template_bg_filtered"]:
                    template_bg_pages += 1
                if pdata["truncate_page1"]:
                    page1_char_truncated = True
                res.page_stats.append({
                    "page": page_num,
                    "route": "native_pdf",
                    "sparse_digital": route == "native_pdf_sparse",
                    "template_bg_filtered": pdata["template_bg_filtered"],
                    "backend": "pypdfium2",
                    "text_chars": text_chars,
                    "gibberish_ratio": round(gib, 4),
                    "total_img_coverage": round(total_img_cov, 3),
                    "drawings": pdata["paths_cnt"],
                    "tables": len(pdata["extracted_tables"]),
                    "embedded_images": emb_count,
                    "vector_charts": vec_count,
                })
                continue

            # route == "rendered_scan_page"
            _flush_skipped_scan_span()
            png_bytes, rw, rh = _encode_pil_png_fast(pdata["pil_im"])
            pdata["pil_im"] = None
            img_idx = len(res.images_to_route)
            res.images_to_route.append(ExtractedImage(
                data=png_bytes,
                mime="image/png",
                label=f"{filename}#p{page_num}",
                width=rw,
                height=rh,
                page_num=page_num,
                is_scanned_page=True,
                position_note=f"第 {page_num}/{total_pages} 页（整页扫描）",
                source_kind="scanned_page",
                page_area_ratio=1.0,
                total_pages=total_pages,
                priority_score=_compute_visual_priority(rw, rh, 1.0, "scanned_page"),
            ))
            res.content_flow.append({"type": "image_ref", "index": img_idx, "page_num": page_num})
            scanned_pages_rendered += 1
            pages_inspected += 1
            pages_emitted += 1
            last_processed_page = page_num
            res.page_stats.append({
                "page": page_num,
                "route": "rendered_scan_page",
                "backend": "pypdfium2",
                "text_chars": text_chars,
                "gibberish_ratio": round(gib, 4),
                "total_img_coverage": round(total_img_cov, 3),
                "rendered_size": [rw, rh],
            })

        # Dispose all chunk PIL refs immediately before next chunk
        for pdata in chunk_raw_pages:
            pdata["pil_im"] = None
            if pdata.get("pil_imgs"):
                pdata["pil_imgs"].clear()
            if pdata.get("vec_crops"):
                pdata["vec_crops"].clear()
        chunk_raw_pages.clear()

        if chunk_char_stop:
            stop_reason = "pdf_max_text_chars"
            break
        if chunk_hit_deadline and next_p_idx < limit:
            stop_reason = "pdf_max_parse_s"
            wall_timeout_hit = True
            break
        if next_p_idx >= limit:
            break

    _flush_skipped_scan_span()

    if stop_reason is None and total_pages > limit:
        stop_reason = page_limit_kind

    if stop_reason in ("pdf_max_pages", "pdf_hard_max_pages"):
        res.warnings.append(_format_pdf_truncation_warning(total_pages, limit, reason=stop_reason))
    elif stop_reason == "pdf_max_text_chars":
        res.warnings.append(
            _format_pdf_truncation_warning(
                total_pages,
                last_processed_page,
                reason="pdf_max_text_chars",
                max_chars=th.pdf_max_text_chars,
                page1_overflow=page1_char_truncated,
            )
        )
    elif stop_reason == "pdf_max_parse_s":
        if total_pages > 0:
            res.warnings.append(
                _format_pdf_truncation_warning(
                    total_pages,
                    last_processed_page,
                    reason="pdf_max_parse_s",
                    max_s=disp_budget_s,
                )
            )
        else:
            sec_str = f"{float(disp_budget_s):g}" if disp_budget_s is not None else "上限"
            res.warnings.append(f"PDF 解析耗时触及单次时间预算上限（{sec_str} 秒），未读入页面。")

    if scanned_pages_skipped_nums:
        res.warnings.append(
            _format_skipped_scans_warning(total_pages, scanned_pages_skipped_nums, th.pdf_max_render_pages)
        )
    if candidate_images_evicted > 0:
        res.warnings.append(
            _format_candidate_eviction_warning(
                total_visual_candidates, th.pdf_max_candidate_images, candidate_images_evicted
            )
        )
    if total_pages > 0 and blank_pages == total_pages and stop_reason is None:
        res.warnings.append(f"PDF 共 {total_pages} 页，全部为空白页（无可读文本、图像或矢量内容）。")

    res.parse_meta = {
        "total_pages": total_pages,
        "pages_inspected": pages_inspected,
        "pages_emitted": pages_emitted,
        "last_processed_page": last_processed_page,
        "digital_pages": digital_pages,
        "sparse_digital_pages": sparse_digital_pages,
        "blank_pages": blank_pages,
        "scanned_pages_rendered": scanned_pages_rendered,
        "scanned_pages_skipped": len(scanned_pages_skipped_nums),
        "skipped_scan_pages": list(scanned_pages_skipped_nums),
        "vector_charts_rendered": vector_charts_rendered,
        "candidate_images_evicted": candidate_images_evicted,
        "template_bg_pages": template_bg_pages,
        "emitted_md_chars": emitted_md_chars,
        "stop_reason": stop_reason,
        "wall_timeout_hit": wall_timeout_hit,
        "elapsed_ms": round((time.monotonic() - t_parse0) * 1000.0, 1),
    }
    return res


def _parse_pdf_pdfplumber(
    data: bytes,
    filename: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None = None,
) -> NativeParseResult:
    """Optional pure-MIT pdfplumber/pdfminer.six PDF backend (uses chunked FIFO pypdfium2 for bitmap/scan render)."""
    import pdfplumber  # type: ignore[import-not-found]

    if pdfium is None or pdfium_c is None:
        raise RuntimeError("pdfplumber backend requires pypdfium2 for image/scan rendering.")

    t_parse0 = time.monotonic()
    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    eff_page_limit, page_limit_kind = th.effective_pdf_page_limit()
    eff_deadline, disp_budget_s = _resolve_pdf_deadline(t_parse0, th, deadline_mono)

    total_pages = 0
    limit = 0
    emitted_md_chars = 0
    pages_inspected = 0
    pages_emitted = 0
    last_processed_page = 0
    digital_pages = 0
    sparse_digital_pages = 0
    blank_pages = 0
    scanned_pages_rendered = 0
    scanned_pages_skipped_nums: list[int] = []
    pending_skipped_scan_span: list[int] = []
    total_visual_candidates = 0
    candidate_images_evicted = 0
    seen_hashes: set[str] = set()
    live_candidate_indices: list[int] = []
    stop_reason: str | None = None
    wall_timeout_hit = False
    page1_char_truncated = False

    def _flush_skipped_scan_span() -> None:
        if not pending_skipped_scan_span:
            return
        p_start, p_end = pending_skipped_scan_span[0], pending_skipped_scan_span[-1]
        span_len = len(pending_skipped_scan_span)
        span_str = _format_page_range_span(p_start, p_end)
        notice = (
            f"> [省略扫描/图像页：{span_str}（共 {span_len} 页），"
            f"超出单次扫描页渲染上限（{th.pdf_max_render_pages} 页）未读入]"
        )
        res.markdown_sections.append(notice)
        res.content_flow.append({"type": "text", "text": notice, "page_num": p_start})
        pending_skipped_scan_span.clear()

    if eff_deadline is not None and time.monotonic() >= eff_deadline:
        stop_reason = "pdf_max_parse_s"
        wall_timeout_hit = True
    else:
        with pdfplumber.open(io.BytesIO(data)) as pdoc:
            total_pages = len(pdoc.pages)
            limit = min(total_pages, eff_page_limit)
            next_p_idx = 0

            while next_p_idx < limit:
                if eff_deadline is not None and time.monotonic() >= eff_deadline:
                    stop_reason = "pdf_max_parse_s"
                    wall_timeout_hit = True
                    break

                chunk_end = min(limit, next_p_idx + th.pdf_lock_chunk_pages)
                plumber_chunk: list[dict[str, Any]] = []
                sim_emitted_chars = emitted_md_chars
                sim_pages_emitted = pages_emitted
                chunk_char_stop = False

                # Phase 1 (lock-free, pure-Python pdfplumber): text & table extraction for this chunk
                for p_idx in range(next_p_idx, chunk_end):
                    if eff_deadline is not None and time.monotonic() >= eff_deadline:
                        stop_reason = "pdf_max_parse_s"
                        wall_timeout_hit = True
                        break
                    pg = pdoc.pages[p_idx]
                    page_num = p_idx + 1
                    pw = max(1.0, float(pg.width))
                    ph = max(1.0, float(pg.height))
                    page_area = pw * ph
                    raw_text = (pg.extract_text() or "").strip()
                    text_chars = len("".join(raw_text.split()))
                    gib, good_chars, bad_chars = _text_quality_from_str(raw_text)

                    img_rects: list[tuple[float, float, float, float]] = []
                    for im_meta in pg.images or []:
                        ix0 = max(0.0, float(im_meta.get("x0", 0.0)))
                        iy0 = max(0.0, float(im_meta.get("top", 0.0)))
                        ix1 = min(pw, float(im_meta.get("x1", 0.0)))
                        iy1 = min(ph, float(im_meta.get("bottom", 0.0)))
                        if ix1 > ix0 and iy1 > iy0:
                            img_rects.append((ix0, iy0, ix1, iy1))
                    total_img_cov = min(1.0, _union_rect_area(img_rects, pw, ph) / page_area)
                    n_lines = len(pg.lines or [])
                    n_rects = len(pg.rects or [])
                    n_curves = len(pg.curves or [])
                    n_rules = n_lines + n_rects
                    paths_cnt = n_lines + n_rects + n_curves
                    est_segments = n_lines * 2 + n_rects * 4 + n_curves * 8

                    route = _classify_pdf_page(
                        text_chars=text_chars,
                        good_chars=good_chars,
                        bad_chars=bad_chars,
                        gib=gib,
                        total_img_cov=total_img_cov,
                        dropped_img_cov=0.0,
                        has_any_img=bool(img_rects),
                        paths_cnt=paths_cnt,
                        total_path_segments=est_segments,
                        shading_cnt=0,
                        invisible_text_ratio=0.0,
                        vector_overflow=paths_cnt > th.pdf_max_paths_per_page,
                        th=th,
                    )

                    if route == "blank_page":
                        plumber_chunk.append({
                            "p_idx": p_idx,
                            "route": "blank_page",
                            "page_num": page_num,
                            "pw": pw,
                            "ph": ph,
                            "text_chars": 0,
                            "gib": 0.0,
                            "total_img_cov": 0.0,
                            "n_rules": n_rules,
                            "has_imgs": False,
                        })
                        next_p_idx = p_idx + 1
                        continue

                    if route in ("native_pdf", "native_pdf_sparse"):
                        hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                        spatial_elems: list[tuple[float, float, int, Any, float]] = []
                        tbl_objs: list[Any] = []
                        if n_rules >= 2:
                            try:
                                tbl_objs = pg.find_tables() or []
                                if not tbl_objs and n_lines >= 2:
                                    tbl_objs = pg.find_tables({"vertical_strategy": "text", "horizontal_strategy": "lines"}) or []
                            except Exception:
                                tbl_objs = []
                        table_bboxes: list[tuple[float, float, float, float]] = []
                        tables_cnt = 0
                        for ft in tbl_objs:
                            try:
                                ext = ft.extract()
                            except Exception:
                                continue
                            md_t = rows_to_markdown_table(ext)
                            if md_t:
                                tables_cnt += 1
                                tb = ft.bbox
                                table_bboxes.append((float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])))
                                spatial_elems.append((float(tb[1]) + 0.5, float(tb[0]), 1, f"**表格 {tables_cnt}**\n{md_t}", float(tb[2])))

                        pwords = pg.extract_words(x_tolerance=2.0, y_tolerance=2.5) or []
                        norm_words = [
                            (
                                float(w["x0"]), float(w["top"]), float(w["x1"]), float(w["bottom"]),
                                float(w["bottom"]), max(6.0, float(w["bottom"]) - float(w["top"])),
                                str(w["text"]), True,
                            )
                            for w in pwords
                            if str(w.get("text") or "").strip()
                        ]
                        txt_blocks = _pdfium_words_to_blocks(norm_words, table_bboxes, pw)
                        for bx0, by0, bx1, _by1, btxt in txt_blocks:
                            if btxt.strip():
                                spatial_elems.append((by0, bx0, 0, btxt.strip(), bx1))
                        if not spatial_elems and raw_text:
                            spatial_elems.append((0.0, 0.0, 0, raw_text, pw))

                        est_chars = _estimate_spatial_text_chars(hdr_line, spatial_elems)
                        if sim_pages_emitted >= 1 and (sim_emitted_chars + est_chars) > th.pdf_max_text_chars:
                            chunk_char_stop = True
                            break
                        trunc_p1 = (sim_pages_emitted == 0 and est_chars > th.pdf_max_text_chars)
                        plumber_chunk.append({
                            "p_idx": p_idx,
                            "route": route,
                            "page_num": page_num,
                            "pw": pw,
                            "ph": ph,
                            "hdr_line": hdr_line,
                            "text_chars": text_chars,
                            "gib": gib,
                            "total_img_cov": total_img_cov,
                            "n_rules": n_rules,
                            "tables_cnt": tables_cnt,
                            "spatial_elems": spatial_elems,
                            "has_imgs": bool(img_rects),
                            "pil_imgs": [],
                            "truncate_page1": trunc_p1,
                        })
                        sim_emitted_chars += min(est_chars, th.pdf_max_text_chars) if trunc_p1 else est_chars
                        sim_pages_emitted += 1
                        next_p_idx = p_idx + 1
                        if trunc_p1:
                            chunk_char_stop = True
                            break
                    else:
                        if scanned_pages_rendered + sum(1 for p in plumber_chunk if p["route"] == "rendered_scan_page") >= th.pdf_max_render_pages:
                            plumber_chunk.append({
                                "p_idx": p_idx,
                                "route": "skipped_scan_budget",
                                "page_num": page_num,
                                "pw": pw,
                                "ph": ph,
                                "text_chars": text_chars,
                                "gib": gib,
                                "total_img_cov": total_img_cov,
                                "has_imgs": False,
                            })
                        else:
                            plumber_chunk.append({
                                "p_idx": p_idx,
                                "route": "rendered_scan_page",
                                "page_num": page_num,
                                "pw": pw,
                                "ph": ph,
                                "text_chars": text_chars,
                                "gib": gib,
                                "total_img_cov": total_img_cov,
                                "has_imgs": True,
                                "pil_im": None,
                                "error": None,
                            })
                            sim_pages_emitted += 1
                        next_p_idx = p_idx + 1
                        # Limit scan renders per chunk to keep PIL RAM and lock hold bounded
                        if sum(1 for p in plumber_chunk if p["route"] == "rendered_scan_page") >= _CHUNK_MAX_SCAN_RENDERS:
                            break

                # Phase 2 (bounded FIFO turn under _PDFIUM_LOCK): ONLY pages needing bitmap/scan extraction
                need_pdfium = [
                    pdata for pdata in plumber_chunk
                    if (pdata["route"] in ("native_pdf", "native_pdf_sparse") and pdata["has_imgs"])
                    or pdata["route"] == "rendered_scan_page"
                ]
                if need_pdfium:
                    if not _acquire_pdfium_with_deadline(eff_deadline):
                        stop_reason = "pdf_max_parse_s"
                        wall_timeout_hit = True
                        for pdata in need_pdfium:
                            pdata["route"] = "timeout_drop"
                    else:
                        try:
                            f_doc = pdfium.PdfDocument(data)
                            try:
                                for pdata in need_pdfium:
                                    if eff_deadline is not None and time.monotonic() >= eff_deadline:
                                        stop_reason = "pdf_max_parse_s"
                                        wall_timeout_hit = True
                                        pdata["route"] = "timeout_drop"
                                        continue
                                    fpg = f_doc[pdata["p_idx"]]
                                    try:
                                        fpw_f, fph_f = fpg.get_size()
                                        fpw = max(1.0, float(fpw_f))
                                        fph = max(1.0, float(fph_f))
                                        if pdata["route"] in ("native_pdf", "native_pdf_sparse"):
                                            rot = int(fpg.get_rotation() or 0)
                                            try:
                                                mb = fpg.get_bbox()
                                                ox, oy = float(mb[0]), float(mb[1])
                                            except Exception:
                                                ox, oy = 0.0, 0.0
                                            pil_imgs: list[tuple[Image.Image, tuple[float, float, float, float], float, float]] = []
                                            for obj in fpg.get_objects(max_depth=5):
                                                if obj.type != pdfium_c.FPDF_PAGEOBJ_IMAGE:
                                                    continue
                                                bm = None
                                                raw_pil = None
                                                pil_copy = None
                                                try:
                                                    px_w, px_h = obj.get_px_size()
                                                    if px_w < th.native_embed_min_w or px_h < th.native_embed_min_h:
                                                        continue
                                                    bl, bb, br, bt = obj.get_bounds()
                                                    x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, fpw, fph, rot)
                                                    cx0, cy0 = max(0.0, x0), max(0.0, y0)
                                                    cx1, cy1 = min(fpw, x1), min(fph, y1)
                                                    if not (cx1 > cx0 and cy1 > cy0):
                                                        continue
                                                    bm = obj.get_bitmap()
                                                    raw_pil = bm.to_pil()
                                                    pil_copy = raw_pil.copy()
                                                except Exception:
                                                    continue
                                                finally:
                                                    raw_pil = None
                                                    if bm is not None:
                                                        _close_pdfium_bitmap_safe(bm)
                                                pil_im = _resize_pil_if_needed(pil_copy, th.pdf_embed_max_dim)
                                                pil_imgs.append((pil_im, (cx0, cy0, cx1, cy1), fpw, fph))
                                            pdata["pil_imgs"] = pil_imgs
                                        else:
                                            scale = th.pdf_render_dpi / 72.0
                                            if max(fpw, fph) * scale > th.pdf_render_max_dim:
                                                scale = th.pdf_render_max_dim / max(1.0, max(fpw, fph))
                                            bm_ren = None
                                            raw_pil = None
                                            try:
                                                bm_ren = fpg.render(scale=scale)
                                                raw_pil = bm_ren.to_pil()
                                                pdata["pil_im"] = raw_pil.copy()
                                            except Exception as exc:
                                                pdata["route"] = "render_error"
                                                pdata["error"] = str(exc)
                                            finally:
                                                raw_pil = None
                                                if bm_ren is not None:
                                                    _close_pdfium_bitmap_safe(bm_ren)
                                    finally:
                                        fpg.close()
                            finally:
                                f_doc.close()
                        finally:
                            _PDFIUM_LOCK.release()

                # Phase 3 (lock-free): PNG encoding, disposal, SHA-256 dedup & spatial emission
                for pdata in plumber_chunk:
                    route = pdata["route"]
                    if route == "timeout_drop":
                        break
                    page_num = pdata["page_num"]
                    pw = pdata["pw"]
                    ph = pdata["ph"]
                    text_chars = pdata["text_chars"]
                    gib = pdata["gib"]
                    total_img_cov = pdata["total_img_cov"]

                    if route == "blank_page":
                        _flush_skipped_scan_span()
                        blank_pages += 1
                        pages_inspected += 1
                        last_processed_page = page_num
                        res.page_stats.append({
                            "page": page_num,
                            "route": "blank_page",
                            "backend": "pdfplumber",
                            "text_chars": 0,
                            "gibberish_ratio": 0.0,
                            "total_img_coverage": 0.0,
                            "drawings": pdata["n_rules"],
                        })
                        continue

                    if route == "skipped_scan_budget":
                        pages_inspected += 1
                        last_processed_page = page_num
                        scanned_pages_skipped_nums.append(page_num)
                        pending_skipped_scan_span.append(page_num)
                        res.page_stats.append({
                            "page": page_num,
                            "route": "skipped_scan_budget",
                            "backend": "pdfplumber",
                            "text_chars": text_chars,
                            "gibberish_ratio": round(gib, 4),
                            "total_img_coverage": round(total_img_cov, 3),
                        })
                        continue

                    if route == "render_error":
                        _flush_skipped_scan_span()
                        pages_inspected += 1
                        last_processed_page = page_num
                        res.warnings.append(f"PDF 第 {page_num}/{total_pages} 页渲染失败，已跳过（{pdata['error']}）。")
                        res.page_stats.append({
                            "page": page_num,
                            "route": "render_error",
                            "backend": "pdfplumber",
                            "error": pdata["error"],
                        })
                        continue

                    if route in ("native_pdf", "native_pdf_sparse"):
                        _flush_skipped_scan_span()
                        spatial_elems = pdata["spatial_elems"]
                        emb_count = 0
                        for pil_im, (cx0, cy0, cx1, cy1), fpw, fph in pdata["pil_imgs"]:
                            nbytes, iw, ih = _encode_pil_png_fast(pil_im, th.pdf_embed_max_dim)
                            if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                                continue
                            ihash = hashlib.sha256(nbytes).hexdigest()
                            if ihash in seen_hashes:
                                continue
                            seen_hashes.add(ihash)
                            emb_count += 1
                            total_visual_candidates += 1
                            bbox_norm = [round(cx0 / fpw, 3), round(cy0 / fph, 3), round(cx1 / fpw, 3), round(cy1 / fph, 3)]
                            area_ratio = round(((cx1 - cx0) * (cy1 - cy0)) / max(1.0, fpw * fph), 4)
                            label = f"{filename}#p{page_num}_img{emb_count}"
                            pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                            img_obj = ExtractedImage(
                                data=nbytes, mime="image/png", label=label, width=iw, height=ih,
                                page_num=page_num, is_scanned_page=False, bbox_norm=bbox_norm, position_note=pos_note,
                                source_kind="embedded_image", page_area_ratio=area_ratio, total_pages=total_pages,
                                priority_score=_compute_visual_priority(iw, ih, area_ratio, "embedded_image"),
                            )
                            img_idx, did_evict = _register_candidate_visual(
                                res, img_obj, live_candidate_indices, th.pdf_max_candidate_images
                            )
                            if did_evict:
                                candidate_images_evicted += 1
                            # Map normalized PDFium bbox back into pdfplumber page space for consistent spatial sort
                            sx0, sy0, sx1 = (cx0 / fpw) * pw, (cy0 / fph) * ph, (cx1 / fpw) * pw
                            spatial_elems.append((sy0, sx0, 2, (img_idx, label, pos_note, iw, ih), sx1))
                        pdata["pil_imgs"].clear()

                        max_ch = th.pdf_max_text_chars if pdata["truncate_page1"] else None
                        added_chars = _sort_and_emit_spatial_page(
                            pdata["hdr_line"], spatial_elems, pw, res, page_num=page_num, max_text_chars=max_ch
                        )
                        emitted_md_chars += added_chars
                        pages_inspected += 1
                        pages_emitted += 1
                        last_processed_page = page_num
                        if route == "native_pdf_sparse":
                            sparse_digital_pages += 1
                        else:
                            digital_pages += 1
                        if pdata["truncate_page1"]:
                            page1_char_truncated = True
                        res.page_stats.append({
                            "page": page_num,
                            "route": "native_pdf",
                            "sparse_digital": route == "native_pdf_sparse",
                            "backend": "pdfplumber",
                            "text_chars": text_chars,
                            "gibberish_ratio": round(gib, 4),
                            "total_img_coverage": round(total_img_cov, 3),
                            "drawings": pdata["n_rules"],
                            "tables": pdata["tables_cnt"],
                            "embedded_images": emb_count,
                        })
                        continue

                    _flush_skipped_scan_span()
                    png_bytes, rw, rh = _encode_pil_png_fast(pdata["pil_im"])
                    pdata["pil_im"] = None
                    img_idx = len(res.images_to_route)
                    res.images_to_route.append(ExtractedImage(
                        data=png_bytes, mime="image/png", label=f"{filename}#p{page_num}",
                        width=rw, height=rh, page_num=page_num, is_scanned_page=True,
                        position_note=f"第 {page_num}/{total_pages} 页（整页扫描）",
                        source_kind="scanned_page", page_area_ratio=1.0, total_pages=total_pages,
                        priority_score=_compute_visual_priority(rw, rh, 1.0, "scanned_page"),
                    ))
                    res.content_flow.append({"type": "image_ref", "index": img_idx, "page_num": page_num})
                    scanned_pages_rendered += 1
                    pages_inspected += 1
                    pages_emitted += 1
                    last_processed_page = page_num
                    res.page_stats.append({
                        "page": page_num,
                        "route": "rendered_scan_page",
                        "backend": "pdfplumber",
                        "text_chars": text_chars,
                        "gibberish_ratio": round(gib, 4),
                        "total_img_coverage": round(total_img_cov, 3),
                        "rendered_size": [rw, rh],
                    })

                for pdata in plumber_chunk:
                    pdata["pil_im"] = None
                    if pdata.get("pil_imgs"):
                        pdata["pil_imgs"].clear()
                plumber_chunk.clear()

                if chunk_char_stop:
                    stop_reason = "pdf_max_text_chars"
                    break
                if wall_timeout_hit:
                    break

    _flush_skipped_scan_span()

    if stop_reason is None and total_pages > limit:
        stop_reason = page_limit_kind

    if stop_reason in ("pdf_max_pages", "pdf_hard_max_pages"):
        res.warnings.append(_format_pdf_truncation_warning(total_pages, limit, reason=stop_reason))
    elif stop_reason == "pdf_max_text_chars":
        res.warnings.append(
            _format_pdf_truncation_warning(
                total_pages,
                last_processed_page,
                reason="pdf_max_text_chars",
                max_chars=th.pdf_max_text_chars,
                page1_overflow=page1_char_truncated,
            )
        )
    elif stop_reason == "pdf_max_parse_s":
        if total_pages > 0:
            res.warnings.append(
                _format_pdf_truncation_warning(
                    total_pages,
                    last_processed_page,
                    reason="pdf_max_parse_s",
                    max_s=disp_budget_s,
                )
            )
        else:
            sec_str = f"{float(disp_budget_s):g}" if disp_budget_s is not None else "上限"
            res.warnings.append(f"PDF 解析耗时触及单次时间预算上限（{sec_str} 秒），未读入页面。")

    if scanned_pages_skipped_nums:
        res.warnings.append(
            _format_skipped_scans_warning(total_pages, scanned_pages_skipped_nums, th.pdf_max_render_pages)
        )
    if candidate_images_evicted > 0:
        res.warnings.append(
            _format_candidate_eviction_warning(
                total_visual_candidates, th.pdf_max_candidate_images, candidate_images_evicted
            )
        )
    if total_pages > 0 and blank_pages == total_pages and stop_reason is None:
        res.warnings.append(f"PDF 共 {total_pages} 页，全部为空白页（无可读文本、图像或矢量内容）。")

    res.parse_meta = {
        "total_pages": total_pages,
        "pages_inspected": pages_inspected,
        "pages_emitted": pages_emitted,
        "last_processed_page": last_processed_page,
        "digital_pages": digital_pages,
        "sparse_digital_pages": sparse_digital_pages,
        "blank_pages": blank_pages,
        "scanned_pages_rendered": scanned_pages_rendered,
        "scanned_pages_skipped": len(scanned_pages_skipped_nums),
        "skipped_scan_pages": list(scanned_pages_skipped_nums),
        "vector_charts_rendered": 0,
        "candidate_images_evicted": candidate_images_evicted,
        "template_bg_pages": 0,
        "emitted_md_chars": emitted_md_chars,
        "stop_reason": stop_reason,
        "wall_timeout_hit": wall_timeout_hit,
        "elapsed_ms": round((time.monotonic() - t_parse0) * 1000.0, 1),
    }
    return res


def _parse_pdf_pymupdf(
    data: bytes,
    filename: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None = None,
) -> NativeParseResult:
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed; set pdf_backend='pypdfium2' or install pymupdf.")
    t_parse0 = time.monotonic()
    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    eff_page_limit, page_limit_kind = th.effective_pdf_page_limit()
    eff_deadline, disp_budget_s = _resolve_pdf_deadline(t_parse0, th, deadline_mono)

    total_pages = 0
    limit = 0
    emitted_md_chars = 0
    pages_inspected = 0
    pages_emitted = 0
    last_processed_page = 0
    digital_pages = 0
    sparse_digital_pages = 0
    blank_pages = 0
    scanned_pages_rendered = 0
    scanned_pages_skipped_nums: list[int] = []
    pending_skipped_scan_span: list[int] = []
    total_visual_candidates = 0
    candidate_images_evicted = 0
    live_candidate_indices: list[int] = []
    stop_reason: str | None = None
    wall_timeout_hit = False
    page1_char_truncated = False

    def _flush_skipped_scan_span() -> None:
        if not pending_skipped_scan_span:
            return
        p_start, p_end = pending_skipped_scan_span[0], pending_skipped_scan_span[-1]
        span_len = len(pending_skipped_scan_span)
        span_str = _format_page_range_span(p_start, p_end)
        notice = (
            f"> [省略扫描/图像页：{span_str}（共 {span_len} 页），"
            f"超出单次扫描页渲染上限（{th.pdf_max_render_pages} 页）未读入]"
        )
        res.markdown_sections.append(notice)
        res.content_flow.append({"type": "text", "text": notice, "page_num": p_start})
        pending_skipped_scan_span.clear()

    if eff_deadline is not None and time.monotonic() >= eff_deadline:
        stop_reason = "pdf_max_parse_s"
        wall_timeout_hit = True
    else:
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            total_pages = len(doc)
            limit = min(total_pages, eff_page_limit)
            seen_hashes: set[str] = set()

            for p_idx in range(limit):
                if eff_deadline is not None and time.monotonic() >= eff_deadline:
                    stop_reason = "pdf_max_parse_s"
                    wall_timeout_hit = True
                    break
                page = doc[p_idx]
                page_num = p_idx + 1
                prect = page.rect
                pw = max(1.0, float(prect.width))
                ph = max(1.0, float(prect.height))
                page_area = pw * ph
                raw_text = (page.get_text("text") or "").strip()
                text_chars = len("".join(raw_text.split()))
                gib, good_chars, bad_chars = _text_quality_from_str(raw_text)

                img_infos = page.get_image_info(xrefs=True)
                img_rects: list[tuple[float, float, float, float]] = []
                dropped_rects: list[tuple[float, float, float, float]] = []
                for info in img_infos:
                    bbox = info.get("bbox")
                    if bbox and len(bbox) == 4:
                        clipped = fitz.Rect(bbox) & prect
                        if not clipped.is_empty:
                            r = (
                                float(clipped.x0 - prect.x0),
                                float(clipped.y0 - prect.y0),
                                float(clipped.x1 - prect.x0),
                                float(clipped.y1 - prect.y0),
                            )
                            img_rects.append(r)
                            iw_m = int(info.get("width") or 0)
                            ih_m = int(info.get("height") or 0)
                            if iw_m < th.native_embed_min_w or ih_m < th.native_embed_min_h:
                                dropped_rects.append(r)
                total_img_cov = min(1.0, _union_rect_area(img_rects, pw, ph) / page_area)
                dropped_img_cov = min(1.0, _union_rect_area(dropped_rects, pw, ph) / page_area)
                drawings = page.get_drawings() or []
                drawings_cnt = len(drawings)
                est_segs = sum(len(d.get("items") or []) for d in drawings[: th.pdf_max_paths_per_page])

                route = _classify_pdf_page(
                    text_chars=text_chars,
                    good_chars=good_chars,
                    bad_chars=bad_chars,
                    gib=gib,
                    total_img_cov=total_img_cov,
                    dropped_img_cov=dropped_img_cov,
                    has_any_img=bool(img_rects),
                    paths_cnt=drawings_cnt,
                    total_path_segments=est_segs,
                    shading_cnt=0,
                    invisible_text_ratio=0.0,
                    vector_overflow=drawings_cnt > th.pdf_max_paths_per_page,
                    th=th,
                )

                if route == "blank_page":
                    _flush_skipped_scan_span()
                    blank_pages += 1
                    pages_inspected += 1
                    last_processed_page = page_num
                    res.page_stats.append({
                        "page": page_num,
                        "route": "blank_page",
                        "backend": "pymupdf",
                        "text_chars": 0,
                        "gibberish_ratio": 0.0,
                        "total_img_coverage": 0.0,
                        "drawings": drawings_cnt,
                    })
                    continue

                if route in ("native_pdf", "native_pdf_sparse"):
                    _flush_skipped_scan_span()
                    hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                    spatial_elems: list[tuple[float, float, int, Any, float]] = []

                    raw_blocks = page.get_text("blocks") or []
                    for blk in raw_blocks:
                        if len(blk) >= 7 and blk[6] == 0:
                            btxt = str(blk[4] or "").strip()
                            if btxt:
                                spatial_elems.append((
                                    float(blk[1] - prect.y0),
                                    float(blk[0] - prect.x0),
                                    0,
                                    btxt,
                                    float(blk[2] - prect.x0),
                                ))
                    if not spatial_elems and raw_text:
                        spatial_elems.append((0.0, 0.0, 0, raw_text, pw))

                    tables_md: list[str] = []
                    if drawings_cnt >= 2:
                        try:
                            tf = page.find_tables()
                            for t_i, tbl in enumerate(getattr(tf, "tables", []) or [], 1):
                                ext = tbl.extract()
                                md_t = rows_to_markdown_table(ext)
                                if md_t:
                                    tbl_str = f"**表格 {t_i}**\n{md_t}"
                                    tables_md.append(tbl_str)
                                    tbbox = getattr(tbl, "bbox", None)
                                    ty = float(tbbox[1] - prect.y0) if tbbox and len(tbbox) == 4 else ph
                                    tx = float(tbbox[0] - prect.x0) if tbbox and len(tbbox) == 4 else 0.0
                                    tx1 = float(tbbox[2] - prect.x0) if tbbox and len(tbbox) == 4 else pw
                                    spatial_elems.append((ty + 0.5, tx, 1, tbl_str, tx1))
                        except Exception:
                            pass

                    est_chars = _estimate_spatial_text_chars(hdr_line, spatial_elems)
                    if pages_emitted >= 1 and (emitted_md_chars + est_chars) > th.pdf_max_text_chars:
                        stop_reason = "pdf_max_text_chars"
                        break
                    trunc_p1 = (pages_emitted == 0 and est_chars > th.pdf_max_text_chars)

                    emb_count = 0
                    for info in img_infos:
                        xref = info.get("xref")
                        if not xref:
                            continue
                        try:
                            base_img = doc.extract_image(int(xref))
                        except Exception:
                            continue
                        ibytes = base_img.get("image")
                        if not ibytes:
                            continue
                        ihash = hashlib.sha256(ibytes).hexdigest()
                        if ihash in seen_hashes:
                            continue
                        norm = _normalize_to_png_or_jpeg(ibytes)
                        if norm is None:
                            continue
                        nbytes, mime, iw, ih = norm
                        if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                            continue
                        seen_hashes.add(ihash)
                        emb_count += 1
                        total_visual_candidates += 1
                        bbox = info.get("bbox")
                        bbox_norm: list[float] | None = None
                        iy, ix, ix1 = ph, 0.0, pw
                        area_ratio = 0.0
                        if bbox and len(bbox) == 4:
                            cl = fitz.Rect(bbox) & prect
                            if not cl.is_empty:
                                iy = float(cl.y0 - prect.y0)
                                ix = float(cl.x0 - prect.x0)
                                ix1 = float(cl.x1 - prect.x0)
                                iy1 = float(cl.y1 - prect.y0)
                                area_ratio = round(((ix1 - ix) * (iy1 - iy)) / page_area, 4)
                                bbox_norm = [round(ix / pw, 3), round(iy / ph, 3), round(ix1 / pw, 3), round(iy1 / ph, 3)]
                        label = f"{filename}#p{page_num}_img{emb_count}"
                        pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                        img_obj = ExtractedImage(
                            data=nbytes, mime=mime, label=label, width=iw, height=ih,
                            page_num=page_num, is_scanned_page=False, bbox_norm=bbox_norm, position_note=pos_note,
                            source_kind="embedded_image", page_area_ratio=area_ratio, total_pages=total_pages,
                            priority_score=_compute_visual_priority(iw, ih, area_ratio, "embedded_image"),
                        )
                        img_idx, did_evict = _register_candidate_visual(
                            res, img_obj, live_candidate_indices, th.pdf_max_candidate_images
                        )
                        if did_evict:
                            candidate_images_evicted += 1
                        spatial_elems.append((iy, ix, 2, (img_idx, label, pos_note, iw, ih), ix1))

                    added_chars = _sort_and_emit_spatial_page(
                        hdr_line,
                        spatial_elems,
                        pw,
                        res,
                        page_num=page_num,
                        max_text_chars=(th.pdf_max_text_chars if trunc_p1 else None),
                    )
                    emitted_md_chars += added_chars
                    pages_inspected += 1
                    pages_emitted += 1
                    last_processed_page = page_num
                    if route == "native_pdf_sparse":
                        sparse_digital_pages += 1
                    else:
                        digital_pages += 1
                    res.page_stats.append({
                        "page": page_num,
                        "route": "native_pdf",
                        "sparse_digital": route == "native_pdf_sparse",
                        "backend": "pymupdf",
                        "text_chars": text_chars,
                        "gibberish_ratio": round(gib, 4),
                        "total_img_coverage": round(total_img_cov, 3),
                        "drawings": drawings_cnt,
                        "tables": len(tables_md),
                        "embedded_images": emb_count,
                    })
                    if trunc_p1:
                        page1_char_truncated = True
                        stop_reason = "pdf_max_text_chars"
                        break
                else:
                    if scanned_pages_rendered >= th.pdf_max_render_pages:
                        pages_inspected += 1
                        last_processed_page = page_num
                        scanned_pages_skipped_nums.append(page_num)
                        pending_skipped_scan_span.append(page_num)
                        res.page_stats.append({
                            "page": page_num,
                            "route": "skipped_scan_budget",
                            "backend": "pymupdf",
                            "text_chars": text_chars,
                            "gibberish_ratio": round(gib, 4),
                            "total_img_coverage": round(total_img_cov, 3),
                        })
                        continue
                    _flush_skipped_scan_span()
                    zoom = th.pdf_render_dpi / 72.0
                    max_side = max(pw, ph)
                    if max_side * zoom > th.pdf_render_max_dim:
                        zoom = th.pdf_render_max_dim / max(1.0, max_side)
                    try:
                        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                        png_bytes = pix.tobytes("png")
                        rw, rh = int(pix.width), int(pix.height)
                    except Exception as exc:
                        pages_inspected += 1
                        last_processed_page = page_num
                        res.warnings.append(f"PDF 第 {page_num}/{total_pages} 页渲染失败，已跳过（{exc}）。")
                        res.page_stats.append({
                            "page": page_num,
                            "route": "render_error",
                            "backend": "pymupdf",
                            "error": str(exc),
                        })
                        continue
                    img_idx = len(res.images_to_route)
                    res.images_to_route.append(ExtractedImage(
                        data=png_bytes,
                        mime="image/png",
                        label=f"{filename}#p{page_num}",
                        width=rw,
                        height=rh,
                        page_num=page_num,
                        is_scanned_page=True,
                        position_note=f"第 {page_num}/{total_pages} 页（整页扫描）",
                        source_kind="scanned_page",
                        page_area_ratio=1.0,
                        total_pages=total_pages,
                        priority_score=_compute_visual_priority(rw, rh, 1.0, "scanned_page"),
                    ))
                    res.content_flow.append({"type": "image_ref", "index": img_idx, "page_num": page_num})
                    scanned_pages_rendered += 1
                    pages_inspected += 1
                    pages_emitted += 1
                    last_processed_page = page_num
                    res.page_stats.append({
                        "page": page_num,
                        "route": "rendered_scan_page",
                        "backend": "pymupdf",
                        "text_chars": text_chars,
                        "gibberish_ratio": round(gib, 4),
                        "total_img_coverage": round(total_img_cov, 3),
                        "rendered_size": [rw, rh],
                    })
        finally:
            doc.close()

    _flush_skipped_scan_span()

    if stop_reason is None and total_pages > limit:
        stop_reason = page_limit_kind

    if stop_reason in ("pdf_max_pages", "pdf_hard_max_pages"):
        res.warnings.append(_format_pdf_truncation_warning(total_pages, limit, reason=stop_reason))
    elif stop_reason == "pdf_max_text_chars":
        res.warnings.append(
            _format_pdf_truncation_warning(
                total_pages,
                last_processed_page,
                reason="pdf_max_text_chars",
                max_chars=th.pdf_max_text_chars,
                page1_overflow=page1_char_truncated,
            )
        )
    elif stop_reason == "pdf_max_parse_s":
        if total_pages > 0:
            res.warnings.append(
                _format_pdf_truncation_warning(
                    total_pages,
                    last_processed_page,
                    reason="pdf_max_parse_s",
                    max_s=disp_budget_s,
                )
            )
        else:
            sec_str = f"{float(disp_budget_s):g}" if disp_budget_s is not None else "上限"
            res.warnings.append(f"PDF 解析耗时触及单次时间预算上限（{sec_str} 秒），未读入页面。")

    if scanned_pages_skipped_nums:
        res.warnings.append(
            _format_skipped_scans_warning(total_pages, scanned_pages_skipped_nums, th.pdf_max_render_pages)
        )
    if candidate_images_evicted > 0:
        res.warnings.append(
            _format_candidate_eviction_warning(
                total_visual_candidates, th.pdf_max_candidate_images, candidate_images_evicted
            )
        )
    if total_pages > 0 and blank_pages == total_pages and stop_reason is None:
        res.warnings.append(f"PDF 共 {total_pages} 页，全部为空白页（无可读文本、图像或矢量内容）。")

    res.parse_meta = {
        "total_pages": total_pages,
        "pages_inspected": pages_inspected,
        "pages_emitted": pages_emitted,
        "last_processed_page": last_processed_page,
        "digital_pages": digital_pages,
        "sparse_digital_pages": sparse_digital_pages,
        "blank_pages": blank_pages,
        "scanned_pages_rendered": scanned_pages_rendered,
        "scanned_pages_skipped": len(scanned_pages_skipped_nums),
        "skipped_scan_pages": list(scanned_pages_skipped_nums),
        "vector_charts_rendered": 0,
        "candidate_images_evicted": candidate_images_evicted,
        "template_bg_pages": 0,
        "emitted_md_chars": emitted_md_chars,
        "stop_reason": stop_reason,
        "wall_timeout_hit": wall_timeout_hit,
        "elapsed_ms": round((time.monotonic() - t_parse0) * 1000.0, 1),
    }
    return res


def parse_pdf_native(
    data: bytes,
    filename: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None = None,
) -> NativeParseResult:
    be = cfg.pdf_backend
    if be == "pypdfium2":
        return _parse_pdf_pypdfium2(data, filename, cfg, deadline_mono=deadline_mono)
    if be == "pdfplumber":
        return _parse_pdf_pdfplumber(data, filename, cfg, deadline_mono=deadline_mono)
    if be == "pymupdf":
        return _parse_pdf_pymupdf(data, filename, cfg, deadline_mono=deadline_mono)
    # "auto": prefer permissive Apache-2.0/BSD pypdfium2 first, then MIT pdfplumber, then optional pymupdf
    if pdfium is not None:
        return _parse_pdf_pypdfium2(data, filename, cfg, deadline_mono=deadline_mono)
    try:
        return _parse_pdf_pdfplumber(data, filename, cfg, deadline_mono=deadline_mono)
    except ImportError:
        pass
    return _parse_pdf_pymupdf(data, filename, cfg, deadline_mono=deadline_mono)


def _iter_docx_blocks(doc: _DocxDocType):
    body = doc.element.body
    for child in body.iterchildren():
        if isinstance(child, CT_P):
            yield DocxParagraph(child, doc)
        elif isinstance(child, CT_Tbl):
            yield DocxTable(child, doc)


def _extract_blip_rids(xml_elem: Any) -> list[str]:
    try:
        rids = xml_elem.xpath('.//*[local-name()="blip"]/@*[local-name()="embed"]')
        return [str(r) for r in rids if r]
    except Exception:
        return []


def parse_docx_native(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    th = cfg.thresholds
    res = NativeParseResult(file_kind="docx")
    doc = DocxDocument(io.BytesIO(data))
    hdr = f"### {filename}（DOCX 原生提取）"
    parts = [hdr]
    res.content_flow.append({"type": "text", "text": hdr})
    tbl_cnt = 0
    tbl_seen = 0
    para_cnt = 0
    seen_hashes: set[str] = set()
    img_cnt = 0

    def _register_docx_image(ibytes: bytes, pos_note: str) -> None:
        nonlocal img_cnt
        ihash = hashlib.sha256(ibytes).hexdigest()
        if ihash in seen_hashes:
            return
        norm = _normalize_to_png_or_jpeg(ibytes)
        if norm is None:
            return
        nbytes, mime, iw, ih = norm
        if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
            return
        seen_hashes.add(ihash)
        img_cnt += 1
        label = f"{filename}#img{img_cnt}"
        img_idx = len(res.images_to_route)
        res.images_to_route.append(ExtractedImage(
            data=nbytes,
            mime=mime,
            label=label,
            width=iw,
            height=ih,
            position_note=pos_note,
            source_kind="embedded_image",
            priority_score=_compute_visual_priority(iw, ih, 0.25, "embedded_image"),
        ))
        parts.append(f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]")
        res.content_flow.append({"type": "image_ref", "index": img_idx})

    for blk in _iter_docx_blocks(doc):
        if isinstance(blk, DocxParagraph):
            txt = blk.text.strip()
            if txt:
                para_cnt += 1
                sname = (blk.style.name or "").lower() if blk.style else ""
                if "heading 1" in sname:
                    line = f"# {txt}"
                elif "heading 2" in sname:
                    line = f"## {txt}"
                elif "heading 3" in sname:
                    line = f"### {txt}"
                else:
                    line = txt
                parts.append(line)
                res.content_flow.append({"type": "text", "text": line})
            # Emit any inline drawings/images anchored inside this exact paragraph!
            for rid in _extract_blip_rids(blk._p):
                rel = doc.part.rels.get(rid)
                if rel is not None and "image" in str(rel.reltype):
                    try:
                        _register_docx_image(rel.target_part.blob, f"第 {max(1, para_cnt)} 段附近")
                    except Exception:
                        pass
        elif isinstance(blk, DocxTable):
            tbl_seen += 1
            rows = [[cell.text.strip() for cell in row.cells] for row in blk.rows]
            md = rows_to_markdown_table(rows)
            if md:
                tbl_cnt += 1
                parts.append(md)
                res.content_flow.append({"type": "text", "text": md})
            for rid in _extract_blip_rids(blk._tbl):
                rel = doc.part.rels.get(rid)
                if rel is not None and "image" in str(rel.reltype):
                    try:
                        _register_docx_image(rel.target_part.blob, f"表格 {tbl_seen} 内")
                    except Exception:
                        pass

    # Catch any remaining unreferenced image parts (e.g. inside textboxes/headers)
    for rel in doc.part.rels.values():
        if "image" not in str(rel.reltype):
            continue
        try:
            _register_docx_image(rel.target_part.blob, "文档附带插图")
        except Exception:
            continue

    res.markdown_sections.append("\n\n".join(parts))
    res.page_stats.append({
        "route": "native_docx",
        "paragraphs": para_cnt,
        "tables": tbl_cnt,
        "embedded_images": img_cnt,
    })
    return res


def parse_xlsx_native(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    th = cfg.thresholds
    res = NativeParseResult(file_kind="xlsx")
    wb = load_workbook(io.BytesIO(data), data_only=True)
    hdr = f"### {filename}（XLSX 原生提取）"
    parts = [hdr]
    res.content_flow.append({"type": "text", "text": hdr})
    sheet_stats: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    img_cnt = 0

    try:
        for ws in wb.worksheets:
            rows: list[list[Any]] = []
            truncated_rows = False
            truncated_cols = False
            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= cfg.xlsx_max_rows_per_sheet:
                    truncated_rows = True
                    break
                if len(row) > cfg.xlsx_max_cols_per_sheet and any(
                    c is not None and str(c).strip() != "" for c in row[cfg.xlsx_max_cols_per_sheet:]
                ):
                    truncated_cols = True
                sliced = list(row[: cfg.xlsx_max_cols_per_sheet])
                if any(c is not None and str(c).strip() != "" for c in sliced):
                    rows.append(sliced)
            if truncated_rows:
                res.warnings.append(
                    f"工作表 `{ws.title}` 超过 {cfg.xlsx_max_rows_per_sheet} 行上限，"
                    f"仅提取前 {cfg.xlsx_max_rows_per_sheet} 行，后续行未读入。"
                )
            if truncated_cols:
                res.warnings.append(
                    f"工作表 `{ws.title}` 超过 {cfg.xlsx_max_cols_per_sheet} 列上限，"
                    f"仅提取前 {cfg.xlsx_max_cols_per_sheet} 列，右侧多余列未读入。"
                )
            md = rows_to_markdown_table(rows)
            if md:
                sec = f"#### 工作表：{ws.title}\n\n{md}"
                if truncated_rows:
                    sec += f"\n\n*(注：工作表 `{ws.title}` 超过 {cfg.xlsx_max_rows_per_sheet} 行，已截断前 {cfg.xlsx_max_rows_per_sheet} 行)*"
                if truncated_cols:
                    sec += f"\n\n*(注：工作表 `{ws.title}` 超过 {cfg.xlsx_max_cols_per_sheet} 列，已截断前 {cfg.xlsx_max_cols_per_sheet} 列)*"
                parts.append(sec)
                res.content_flow.append({"type": "text", "text": sec})

            for im_obj in getattr(ws, "_images", []) or []:
                try:
                    ibytes = im_obj._data()
                except Exception:
                    continue
                ihash = hashlib.sha256(ibytes).hexdigest()
                if ihash in seen_hashes:
                    continue
                norm = _normalize_to_png_or_jpeg(ibytes)
                if norm is None:
                    continue
                nbytes, mime, iw, ih = norm
                if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                    continue
                seen_hashes.add(ihash)
                img_cnt += 1
                label = f"{filename}#{ws.title}_img{img_cnt}"
                pos_note = f"工作表 `{ws.title}`"
                img_idx = len(res.images_to_route)
                res.images_to_route.append(ExtractedImage(
                    data=nbytes,
                    mime=mime,
                    label=label,
                    width=iw,
                    height=ih,
                    position_note=pos_note,
                    source_kind="embedded_image",
                    priority_score=_compute_visual_priority(iw, ih, 0.25, "embedded_image"),
                ))
                parts.append(f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]")
                res.content_flow.append({"type": "image_ref", "index": img_idx})
            sheet_stats.append({
                "sheet": ws.title,
                "rows": len(rows),
                "truncated": truncated_rows,
                "truncated_cols": truncated_cols,
            })
    finally:
        wb.close()

    res.markdown_sections.append("\n\n".join(parts))
    res.page_stats.append({"route": "native_xlsx", "sheets": sheet_stats, "embedded_images": img_cnt})
    return res


def parse_pptx_native(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    th = cfg.thresholds
    res = NativeParseResult(file_kind="pptx")
    prs = Presentation(io.BytesIO(data))
    sw = max(1.0, float(prs.slide_width or 1))
    sh = max(1.0, float(prs.slide_height or 1))
    total_slides = len(prs.slides)
    hdr = f"### {filename}（PPTX 原生提取，共 {total_slides} 页）"
    parts = [hdr]
    res.content_flow.append({"type": "text", "text": hdr})
    seen_hashes: set[str] = set()
    img_cnt = 0

    for s_idx, slide in enumerate(prs.slides, 1):
        s_hdr = f"#### Slide {s_idx}"
        s_lines = [s_hdr]
        res.content_flow.append({"type": "text", "text": s_hdr})

        ordered_shapes = sorted(
            slide.shapes,
            key=lambda sp: (int(getattr(sp, "top", 0) or 0), int(getattr(sp, "left", 0) or 0)),
        )
        for shape in ordered_shapes:
            if shape.has_text_frame:
                txt = "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                if txt:
                    s_lines.append(txt)
                    res.content_flow.append({"type": "text", "text": txt})
            if shape.has_table:
                rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
                md = rows_to_markdown_table(rows)
                if md:
                    s_lines.append(md)
                    res.content_flow.append({"type": "text", "text": md})
            if shape.shape_type == 13:  # PICTURE
                try:
                    ibytes = shape.image.blob
                except Exception:
                    continue
                ihash = hashlib.sha256(ibytes).hexdigest()
                if ihash in seen_hashes:
                    continue
                norm = _normalize_to_png_or_jpeg(ibytes)
                if norm is None:
                    continue
                nbytes, mime, iw, ih = norm
                if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                    continue
                seen_hashes.add(ihash)
                img_cnt += 1
                bbox_norm: list[float] | None = None
                try:
                    x0 = max(0.0, float(shape.left) / sw)
                    y0 = max(0.0, float(shape.top) / sh)
                    x1 = min(1.0, float(shape.left + shape.width) / sw)
                    y1 = min(1.0, float(shape.top + shape.height) / sh)
                    bbox_norm = [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)]
                except Exception:
                    bbox_norm = None
                label = f"{filename}#s{s_idx}_img{img_cnt}"
                pos_note = format_spatial_position(bbox_norm, f"Slide {s_idx}/{total_slides}")
                area_ratio = (
                    round(max(0.0, (bbox_norm[2] - bbox_norm[0]) * (bbox_norm[3] - bbox_norm[1])), 4)
                    if bbox_norm is not None
                    else 0.25
                )
                img_idx = len(res.images_to_route)
                res.images_to_route.append(ExtractedImage(
                    data=nbytes,
                    mime=mime,
                    label=label,
                    width=iw,
                    height=ih,
                    page_num=s_idx,
                    bbox_norm=bbox_norm,
                    position_note=pos_note,
                    source_kind="embedded_image",
                    page_area_ratio=area_ratio,
                    total_pages=total_slides,
                    priority_score=_compute_visual_priority(iw, ih, area_ratio, "embedded_image"),
                ))
                s_lines.append(f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]")
                res.content_flow.append({"type": "image_ref", "index": img_idx, "page_num": s_idx})
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                note_line = f"> 备注：{notes}"
                s_lines.append(note_line)
                res.content_flow.append({"type": "text", "text": note_line})
        parts.append("\n\n".join(s_lines))

    res.markdown_sections.append("\n\n".join(parts))
    res.page_stats.append({"route": "native_pptx", "slides": total_slides, "embedded_images": img_cnt})
    return res


class _SimpleHTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = False
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip = True
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self.chunks.append(data)


def parse_text_native(data: bytes, filename: str, ext: str, mime: str, cfg: DocRouterConfig) -> NativeParseResult:
    text = data.decode("utf-8", errors="replace")
    truncated = False
    if len(text) > cfg.text_max_chars:
        text = text[: cfg.text_max_chars]
        truncated = True

    m = (mime or "").lower().split(";")[0].strip()
    if ext in _SAFE_TEXT_KINDS:
        safe_kind = _SAFE_TEXT_KINDS[ext]
    elif m == "text/csv":
        safe_kind = "csv"
    elif m == "text/tab-separated-values":
        safe_kind = "tsv"
    elif m == "text/html":
        safe_kind = "html"
    elif m == "application/json":
        safe_kind = "json"
    elif m == "text/markdown":
        safe_kind = "md"
    else:
        safe_kind = "text"

    res = NativeParseResult(file_kind=safe_kind)
    csv_truncated = False
    if safe_kind in ("csv", "tsv"):
        delim = "\t" if safe_kind == "tsv" else ","
        rows = list(islice(csv.reader(io.StringIO(text), delimiter=delim), 401))
        if len(rows) > 400:
            rows = rows[:400]
            csv_truncated = True
            res.warnings.append(f"{safe_kind.upper()} 文件超过 400 行上限，仅提取前 400 行，后续行未读入。")
        md = rows_to_markdown_table(rows)
        body = md or text[:20000]
    elif safe_kind == "html":
        parser = _SimpleHTMLText()
        parser.feed(text)
        body = re.sub(r"\n{3,}", "\n\n", "".join(parser.chunks)).strip()
    elif safe_kind == "json":
        try:
            body = f"```json\n{json.dumps(json.loads(text), ensure_ascii=False, indent=2)}\n```"
        except Exception:
            body = text
    else:
        body = text

    if truncated:
        body += f"\n\n*(注：文本超过 {cfg.text_max_chars} 字符上限，已截断)*"
        res.warnings.append(
            f"文本文件超过 {cfg.text_max_chars:,} 字符上限，仅提取前 {cfg.text_max_chars:,} 字符，尾部内容未读入。"
        )
    sec = f"### {filename}\n\n{body}"
    res.markdown_sections.append(sec)
    res.content_flow.append({"type": "text", "text": sec})
    res.page_stats.append({
        "route": f"native_{safe_kind}",
        "chars": len(text),
        "truncated": truncated,
        "csv_rows_truncated": csv_truncated,
    })
    return res


def detect_file_kind(filename: str, mime: str, data: bytes) -> str:
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    m = (mime or "").lower().split(";")[0].strip()

    if m == "application/pdf" or data[:5] == b"%PDF-":
        return "pdf"
    if "wordprocessingml" in m:
        return "docx"
    if "spreadsheetml" in m:
        return "xlsx"
    if "presentationml" in m:
        return "pptx"
    if m.startswith("text/") or m == "application/json":
        return "text"
    if m.startswith("image/"):
        return "image"

    if ext == ".pdf":
        return "pdf"
    if ext == ".docx":
        return "docx"
    if ext == ".xlsx":
        return "xlsx"
    if ext == ".pptx":
        return "pptx"
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
        return "image"
    if ext in _SAFE_TEXT_KINDS:
        return "text"

    if (
        data[:8] == b"\x89PNG\r\n\x1a\n"
        or data[:3] == b"\xff\xd8\xff"
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    ):
        return "image"
    return "unknown"


def parse_document_native(
    data: bytes,
    filename: str,
    mime: str,
    cfg: DocRouterConfig,
    deadline_mono: float | None = None,
) -> NativeParseResult:
    kind = detect_file_kind(filename, mime, data)
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if kind == "pdf":
        return parse_pdf_native(data, filename, cfg, deadline_mono=deadline_mono)
    if kind == "docx":
        return parse_docx_native(data, filename, cfg)
    if kind == "xlsx":
        return parse_xlsx_native(data, filename, cfg)
    if kind == "pptx":
        return parse_pptx_native(data, filename, cfg)
    if kind == "text":
        return parse_text_native(data, filename, ext, mime, cfg)
    if kind == "image":
        norm = _normalize_to_png_or_jpeg(data)
        if norm is None:
            raise ValueError(f"Unreadable image bytes for {filename}")
        nbytes, nmime, w, h = norm
        res = NativeParseResult(file_kind="image")
        res.images_to_route.append(ExtractedImage(
            data=nbytes,
            mime=nmime,
            label=filename or "image",
            width=w,
            height=h,
            source_kind="image",
            page_area_ratio=1.0,
            priority_score=_compute_visual_priority(w, h, 1.0, "image"),
        ))
        res.content_flow.append({"type": "image_ref", "index": 0})
        return res
    raise ValueError(f"Unsupported file format: filename={filename!r} mime={mime!r}")
