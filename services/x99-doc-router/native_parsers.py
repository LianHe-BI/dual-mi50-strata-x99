"""Zero-OCR native document parsers with true inline spatial ordering & pluggable PDF backend.

Supports digital PDF, DOCX, XLSX, PPTX, HTML, CSV/TSV, JSON, and plain text.
Preserves exact document reading order (`content_flow`) and page-relative spatial coordinates (`bbox_norm`)
so images/charts stay interleaved at their exact original positions between surrounding paragraphs.
"""
from __future__ import annotations

import csv
import ctypes
from dataclasses import dataclass, field
import hashlib
from html.parser import HTMLParser
import io
from itertools import islice
import json
import re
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

from config import DocRouterConfig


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
    """An embedded raster image or rendered scanned PDF page ready for the 3-tier image router."""
    data: bytes
    mime: str
    label: str
    width: int
    height: int
    page_num: int | None = None
    is_scanned_page: bool = False
    bbox_norm: list[float] | None = None  # [x0/W, y0/H, x1/W, y1/H] in [0, 1]
    position_note: str = ""


@dataclass
class NativeParseResult:
    """Result of native parsing with exact inline reading-order flow (`content_flow`)."""
    file_kind: str
    markdown_sections: list[str] = field(default_factory=list)
    images_to_route: list[ExtractedImage] = field(default_factory=list)
    content_flow: list[dict[str, Any]] = field(default_factory=list)
    page_stats: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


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
) -> None:
    """Column-aware spatial reading order (normalized to x in [0, pw]) emitting exact inline content_flow."""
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

    page_md_parts: list[str] = [hdr_line]
    res.content_flow.append({"type": "text", "text": hdr_line})
    for _y, _x, ekind, epayload, _x1 in spatial_elems:
        if ekind in (0, 1):
            page_md_parts.append(epayload)
            res.content_flow.append({"type": "text", "text": epayload})
        else:
            img_idx, label, pos_note, iw, ih = epayload
            anchor = f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]"
            page_md_parts.append(anchor)
            res.content_flow.append({"type": "image_ref", "index": img_idx})

    res.markdown_sections.append("\n\n".join(page_md_parts))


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
) -> list[tuple[tuple[float, float, float, float], str]]:
    """Detect academic 3-line / horizontal-rule (booktabs) tables via baseline-origin XY whitespace cuts."""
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
        while len(trimmed) >= 3:
            y0 = 0.5 * (trimmed[0][1] + trimmed[0][3])
            y1 = 0.5 * (trimmed[1][1] + trimmed[1][3])
            if y0 < ph * 0.14 and (y1 - y0) > max(85.0, ph * 0.10):
                trimmed.pop(0)
            else:
                break
        while len(trimmed) >= 3:
            y_last = 0.5 * (trimmed[-1][1] + trimmed[-1][3])
            y_prev = 0.5 * (trimmed[-2][1] + trimmed[-2][3])
            if y_last > ph * 0.84 and (y_last - y_prev) > max(85.0, ph * 0.10):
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
            if (ty0 < ph * 0.14 and ty1 > ph * 0.84) or (ty1 - ty0) > ph * 0.50:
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
            if med_cell_len > 36:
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


def _encode_pil_png_fast(pil_im: Image.Image) -> tuple[bytes, int, int]:
    if pil_im.mode in ("RGBA", "LA") or (pil_im.mode == "P" and "transparency" in pil_im.info):
        rgba = pil_im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    elif pil_im.mode != "RGB":
        rgb = pil_im.convert("RGB")
    else:
        rgb = pil_im
    buf = io.BytesIO()
    rgb.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), rgb.width, rgb.height


def _pdfium_gibberish_ratio(tp: Any, raw_text: str) -> float:
    """Compute gibberish ratio including PDFium unmapped-CMap glyphs (u==0) while respecting UTF-16 surrogate pairs."""
    gib_raw = _gibberish_ratio(raw_text)
    n = pdfium_c.FPDFText_CountChars(tp.raw)
    if n <= 0:
        return 1.0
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
        return 1.0
    return max(gib_raw, bad / tot)


def _parse_pdf_pypdfium2(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    """Full-parity permissive-license (Apache-2.0 / BSD-3-Clause) PDF backend powered by Google PDFium."""
    if pdfium is None or pdfium_c is None:
        raise RuntimeError("pypdfium2 is not installed; install pypdfium2 or choose another pdf_backend.")

    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    pdf = pdfium.PdfDocument(data)
    try:
        total_pages = len(pdf)
        limit = min(total_pages, th.pdf_max_pages)
        if total_pages > limit:
            res.warnings.append(f"PDF 共 {total_pages} 页，按上限截取前 {limit} 页处理。")
        seen_hashes: set[str] = set()

        for p_idx in range(limit):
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
                gib = _pdfium_gibberish_ratio(tp, raw_text)

                # Single pass over PDFium page objects: vector rules + embedded image bounds
                hlines: list[tuple[float, float, float, float]] = []
                vlines: list[tuple[float, float, float, float]] = []
                img_objs: list[tuple[Any, tuple[float, float, float, float]]] = []
                paths_cnt = 0
                covered_area = 0.0
                fill_c = ctypes.c_int()
                stroke_c = ctypes.c_int()

                for obj in page.get_objects(max_depth=5):
                    otype = obj.type
                    if otype == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                        try:
                            bl, bb, br, bt = obj.get_bounds()
                        except Exception:
                            continue
                        x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, pw, ph, rot)
                        cx0, cy0 = max(0.0, x0), max(0.0, y0)
                        cx1, cy1 = min(pw, x1), min(ph, y1)
                        if cx1 > cx0 and cy1 > cy0:
                            covered_area += (cx1 - cx0) * (cy1 - cy0)
                            img_objs.append((obj, (cx0, cy0, cx1, cy1)))
                    elif otype == pdfium_c.FPDF_PAGEOBJ_PATH:
                        paths_cnt += 1
                        try:
                            bl, bb, br, bt = obj.get_bounds()
                        except Exception:
                            continue
                        x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, pw, ph, rot)
                        bw = x1 - x0
                        bh = y1 - y0
                        if bh <= 4.5 and bw >= 20.0:
                            hlines.append((x0, y0, x1, y1))
                        elif bw <= 4.5 and bh >= 12.0:
                            vlines.append((x0, y0, x1, y1))
                        elif bw >= 20.0 and bh >= 10.0:
                            nseg = pdfium_c.FPDFPath_CountSegments(obj.raw)
                            if nseg in (4, 5):
                                if pdfium_c.FPDFPath_GetDrawMode(obj.raw, ctypes.byref(fill_c), ctypes.byref(stroke_c)):
                                    if stroke_c.value != 0:
                                        hlines.append((x0, y0, x1, y0))
                                        hlines.append((x0, y1, x1, y1))
                                        vlines.append((x0, y0, x0, y1))
                                        vlines.append((x1, y0, x1, y1))

                total_img_cov = min(1.0, covered_area / page_area)
                is_digital = (
                    text_chars >= th.pdf_min_text_chars
                    and gib < th.pdf_max_gibberish_ratio
                    and total_img_cov < th.pdf_max_full_image_coverage
                )

                if is_digital:
                    hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                    spatial_elems: list[tuple[float, float, int, Any, float]] = []

                    words = _pdfium_extract_page_words(tp, ox, oy, pw, ph, rot)

                    # 1. Native tables (gridded + academic booktabs) only when >= 2 horizontal rules exist
                    extracted_tables: list[tuple[tuple[float, float, float, float], str]] = []
                    if len(hlines) >= 2 and words:
                        grid_tbls = _extract_gridded_tables_pdfium(words, hlines, vlines)
                        extracted_tables.extend(grid_tbls)
                        used_boxes = [t[0] for t in grid_tbls]
                        book_tbls = _extract_booktabs_tables_pdfium(words, hlines, used_boxes, pw, ph)
                        extracted_tables.extend(book_tbls)

                    table_bboxes = [t[0] for t in extracted_tables]
                    for t_i, (tbbox, md_t) in enumerate(extracted_tables, 1):
                        tbl_str = f"**表格 {t_i}**\n{md_t}"
                        spatial_elems.append((tbbox[1] + 0.5, tbbox[0], 1, tbl_str, tbbox[2]))

                    # 2. Spatially ordered text blocks (excluding duplicate text inside extracted tables)
                    txt_blocks = _pdfium_words_to_blocks(words, table_bboxes, pw)
                    for bx0, by0, bx1, _by1, btxt in txt_blocks:
                        if btxt.strip():
                            spatial_elems.append((by0, bx0, 0, btxt.strip(), bx1))
                    if not spatial_elems and raw_text:
                        spatial_elems.append((0.0, 0.0, 0, raw_text, pw))

                    # 3. Embedded raster images with clipped bbox_norm & inline position
                    emb_count = 0
                    for obj, (cx0, cy0, cx1, cy1) in img_objs:
                        try:
                            px_w, px_h = obj.get_px_size()
                            if px_w < th.native_embed_min_w or px_h < th.native_embed_min_h:
                                continue
                            # obj.get_bitmap() is a foreign bitmap owned by page; copy pixels so page.close() is safe
                            pil_im = obj.get_bitmap().to_pil().copy()
                        except Exception:
                            continue
                        nbytes, iw, ih = _encode_pil_png_fast(pil_im)
                        if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                            continue
                        ihash = hashlib.sha256(nbytes).hexdigest()
                        if ihash in seen_hashes:
                            continue
                        seen_hashes.add(ihash)
                        emb_count += 1
                        bbox_norm = [
                            round(cx0 / pw, 3),
                            round(cy0 / ph, 3),
                            round(cx1 / pw, 3),
                            round(cy1 / ph, 3),
                        ]
                        label = f"{filename}#p{page_num}_img{emb_count}"
                        pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                        img_idx = len(res.images_to_route)
                        res.images_to_route.append(ExtractedImage(
                            data=nbytes,
                            mime="image/png",
                            label=label,
                            width=iw,
                            height=ih,
                            page_num=page_num,
                            is_scanned_page=False,
                            bbox_norm=bbox_norm,
                            position_note=pos_note,
                        ))
                        spatial_elems.append((cy0, cx0, 2, (img_idx, label, pos_note, iw, ih), cx1))

                    _sort_and_emit_spatial_page(hdr_line, spatial_elems, pw, res)
                    res.page_stats.append({
                        "page": page_num,
                        "route": "native_pdf",
                        "backend": "pypdfium2",
                        "text_chars": text_chars,
                        "gibberish_ratio": round(gib, 4),
                        "total_img_coverage": round(total_img_cov, 3),
                        "drawings": paths_cnt,
                        "tables": len(extracted_tables),
                        "embedded_images": emb_count,
                    })
                else:
                    scale = th.pdf_render_dpi / 72.0
                    if max(pw, ph) * scale > th.pdf_render_max_dim:
                        scale = th.pdf_render_max_dim / max(1.0, max(pw, ph))
                    bm_ren = page.render(scale=scale)
                    try:
                        pil_im = bm_ren.to_pil().copy()
                    finally:
                        bm_ren.close()
                    png_bytes, rw, rh = _encode_pil_png_fast(pil_im)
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
                    ))
                    res.content_flow.append({"type": "image_ref", "index": img_idx})
                    res.page_stats.append({
                        "page": page_num,
                        "route": "rendered_scan_page",
                        "backend": "pypdfium2",
                        "text_chars": text_chars,
                        "gibberish_ratio": round(gib, 4),
                        "total_img_coverage": round(total_img_cov, 3),
                        "rendered_size": [rw, rh],
                    })
            finally:
                if tp is not None:
                    tp.close()
                page.close()
    finally:
        pdf.close()
    return res


def _parse_pdf_pdfplumber(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    """Optional pure-MIT pdfplumber/pdfminer.six PDF backend (uses pypdfium2 for bitmap/scan render)."""
    import pdfplumber  # type: ignore[import-not-found]

    if pdfium is None or pdfium_c is None:
        raise RuntimeError("pdfplumber backend requires pypdfium2 for image/scan rendering.")

    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    f_doc = pdfium.PdfDocument(data)
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdoc:
            total_pages = len(pdoc.pages)
            limit = min(total_pages, th.pdf_max_pages)
            if total_pages > limit:
                res.warnings.append(f"PDF 共 {total_pages} 页，按上限截取前 {limit} 页处理。")
            seen_hashes: set[str] = set()

            for p_idx in range(limit):
                pg = pdoc.pages[p_idx]
                fpg = f_doc[p_idx]
                try:
                    page_num = p_idx + 1
                    pw = max(1.0, float(pg.width))
                    ph = max(1.0, float(pg.height))
                    page_area = pw * ph
                    raw_text = (pg.extract_text() or "").strip()
                    text_chars = len("".join(raw_text.split()))
                    gib = _gibberish_ratio(raw_text)

                    covered_area = 0.0
                    for im_meta in pg.images or []:
                        ix0 = max(0.0, float(im_meta.get("x0", 0.0)))
                        iy0 = max(0.0, float(im_meta.get("top", 0.0)))
                        ix1 = min(pw, float(im_meta.get("x1", 0.0)))
                        iy1 = min(ph, float(im_meta.get("bottom", 0.0)))
                        if ix1 > ix0 and iy1 > iy0:
                            covered_area += (ix1 - ix0) * (iy1 - iy0)
                    total_img_cov = min(1.0, covered_area / page_area)

                    is_digital = (
                        text_chars >= th.pdf_min_text_chars
                        and gib < th.pdf_max_gibberish_ratio
                        and total_img_cov < th.pdf_max_full_image_coverage
                    )

                    if is_digital:
                        hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                        spatial_elems: list[tuple[float, float, int, Any, float]] = []

                        # 1. Native tables via pdfplumber (guarded against malformed path exceptions)
                        n_rules = len(pg.lines or []) + len(pg.rects or [])
                        tbl_objs: list[Any] = []
                        if n_rules >= 2:
                            try:
                                tbl_objs = pg.find_tables() or []
                                if not tbl_objs and len(pg.lines or []) >= 2:
                                    tbl_objs = pg.find_tables({"vertical_strategy": "text", "horizontal_strategy": "lines"}) or []
                            except Exception:
                                tbl_objs = []
                        table_bboxes: list[tuple[float, float, float, float]] = []
                        tables_cnt = 0
                        for t_i, ft in enumerate(tbl_objs, 1):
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

                        # 2. Text blocks from pdfplumber words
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

                        # 3. Embedded images rendered via PDFium object bitmaps
                        rot = int(fpg.get_rotation() or 0)
                        try:
                            mb = fpg.get_bbox()
                            ox, oy = float(mb[0]), float(mb[1])
                        except Exception:
                            ox, oy = 0.0, 0.0
                        emb_count = 0
                        for obj in fpg.get_objects(max_depth=5):
                            if obj.type != pdfium_c.FPDF_PAGEOBJ_IMAGE:
                                continue
                            try:
                                px_w, px_h = obj.get_px_size()
                                if px_w < th.native_embed_min_w or px_h < th.native_embed_min_h:
                                    continue
                                bl, bb, br, bt = obj.get_bounds()
                                pil_im = obj.get_bitmap().to_pil().copy()
                            except Exception:
                                continue
                            nbytes, iw, ih = _encode_pil_png_fast(pil_im)
                            if iw < th.native_embed_min_w or ih < th.native_embed_min_h:
                                continue
                            ihash = hashlib.sha256(nbytes).hexdigest()
                            if ihash in seen_hashes:
                                continue
                            seen_hashes.add(ihash)
                            emb_count += 1
                            x0, y0, x1, y1 = _pdf_box_to_topdown(bl, bb, br, bt, ox, oy, pw, ph, rot)
                            cx0, cy0, cx1, cy1 = max(0.0, x0), max(0.0, y0), min(pw, x1), min(ph, y1)
                            bbox_norm = [round(cx0 / pw, 3), round(cy0 / ph, 3), round(cx1 / pw, 3), round(cy1 / ph, 3)]
                            label = f"{filename}#p{page_num}_img{emb_count}"
                            pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                            img_idx = len(res.images_to_route)
                            res.images_to_route.append(ExtractedImage(
                                data=nbytes, mime="image/png", label=label, width=iw, height=ih,
                                page_num=page_num, is_scanned_page=False, bbox_norm=bbox_norm, position_note=pos_note,
                            ))
                            spatial_elems.append((cy0, cx0, 2, (img_idx, label, pos_note, iw, ih), cx1))

                        _sort_and_emit_spatial_page(hdr_line, spatial_elems, pw, res)
                        res.page_stats.append({
                            "page": page_num,
                            "route": "native_pdf",
                            "backend": "pdfplumber",
                            "text_chars": text_chars,
                            "gibberish_ratio": round(gib, 4),
                            "total_img_coverage": round(total_img_cov, 3),
                            "drawings": n_rules,
                            "tables": tables_cnt,
                            "embedded_images": emb_count,
                        })
                    else:
                        scale = th.pdf_render_dpi / 72.0
                        if max(pw, ph) * scale > th.pdf_render_max_dim:
                            scale = th.pdf_render_max_dim / max(1.0, max(pw, ph))
                        bm_ren = fpg.render(scale=scale)
                        try:
                            pil_im = bm_ren.to_pil().copy()
                        finally:
                            bm_ren.close()
                        png_bytes, rw, rh = _encode_pil_png_fast(pil_im)
                        img_idx = len(res.images_to_route)
                        res.images_to_route.append(ExtractedImage(
                            data=png_bytes, mime="image/png", label=f"{filename}#p{page_num}",
                            width=rw, height=rh, page_num=page_num, is_scanned_page=True,
                            position_note=f"第 {page_num}/{total_pages} 页（整页扫描）",
                        ))
                        res.content_flow.append({"type": "image_ref", "index": img_idx})
                        res.page_stats.append({
                            "page": page_num,
                            "route": "rendered_scan_page",
                            "backend": "pdfplumber",
                            "text_chars": text_chars,
                            "gibberish_ratio": round(gib, 4),
                            "total_img_coverage": round(total_img_cov, 3),
                            "rendered_size": [rw, rh],
                        })
                finally:
                    fpg.close()
    finally:
        f_doc.close()
    return res


def _parse_pdf_pymupdf(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed; set pdf_backend='pypdfium2' or install pymupdf.")
    th = cfg.thresholds
    res = NativeParseResult(file_kind="pdf")
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        total_pages = len(doc)
        limit = min(total_pages, th.pdf_max_pages)
        if total_pages > limit:
            res.warnings.append(f"PDF 共 {total_pages} 页，按上限截取前 {limit} 页处理。")
        seen_hashes: set[str] = set()

        for p_idx in range(limit):
            page = doc[p_idx]
            page_num = p_idx + 1
            prect = page.rect
            pw = max(1.0, float(prect.width))
            ph = max(1.0, float(prect.height))
            page_area = pw * ph
            raw_text = (page.get_text("text") or "").strip()
            text_chars = len("".join(raw_text.split()))
            gib = _gibberish_ratio(raw_text)

            img_infos = page.get_image_info(xrefs=True)
            covered_area = 0.0
            for info in img_infos:
                bbox = info.get("bbox")
                if bbox and len(bbox) == 4:
                    clipped = fitz.Rect(bbox) & prect
                    if not clipped.is_empty:
                        covered_area += float(clipped.width * clipped.height)
            total_img_cov = min(1.0, covered_area / page_area)

            is_digital = (
                text_chars >= th.pdf_min_text_chars
                and gib < th.pdf_max_gibberish_ratio
                and total_img_cov < th.pdf_max_full_image_coverage
            )

            if is_digital:
                hdr_line = f"### {filename} · 第 {page_num}/{total_pages} 页（原生文本提取）"
                # Collect spatial elements on this page for true inline text-table-image interleaving!
                # Each element: (sort_y, sort_x, kind, payload, x1)
                # kind: 0=text, 1=table, 2=image_ref
                spatial_elems: list[tuple[float, float, int, Any, float]] = []

                # 1. Text blocks with exact normalized (x0-prect.x0, y0-prect.y0, ...) coordinates from PyMuPDF
                raw_blocks = page.get_text("blocks") or []
                for blk in raw_blocks:
                    if len(blk) >= 7 and blk[6] == 0:  # text block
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

                # 2. Native PDF tables — skip expensive find_tables() on pure-text pages with <2 vector drawings!
                tables_md: list[str] = []
                drawings_cnt = len(page.get_drawings())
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

                # 3. Embedded images with exact clipped page-relative bbox_norm & inline position!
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
                    bbox = info.get("bbox")
                    bbox_norm: list[float] | None = None
                    iy, ix, ix1 = ph, 0.0, pw
                    if bbox and len(bbox) == 4:
                        cl = fitz.Rect(bbox) & prect
                        if not cl.is_empty:
                            iy = float(cl.y0 - prect.y0)
                            ix = float(cl.x0 - prect.x0)
                            ix1 = float(cl.x1 - prect.x0)
                            bbox_norm = [
                                round(ix / pw, 3),
                                round(iy / ph, 3),
                                round(ix1 / pw, 3),
                                round(float(cl.y1 - prect.y0) / ph, 3),
                            ]
                    label = f"{filename}#p{page_num}_img{emb_count}"
                    pos_note = format_spatial_position(bbox_norm, f"第 {page_num}/{total_pages} 页")
                    img_idx = len(res.images_to_route)
                    res.images_to_route.append(ExtractedImage(
                        data=nbytes,
                        mime=mime,
                        label=label,
                        width=iw,
                        height=ih,
                        page_num=page_num,
                        is_scanned_page=False,
                        bbox_norm=bbox_norm,
                        position_note=pos_note,
                    ))
                    spatial_elems.append((iy, ix, 2, (img_idx, label, pos_note, iw, ih), ix1))

                _sort_and_emit_spatial_page(hdr_line, spatial_elems, pw, res)
                res.page_stats.append({
                    "page": page_num,
                    "route": "native_pdf",
                    "backend": "pymupdf",
                    "text_chars": text_chars,
                    "gibberish_ratio": round(gib, 4),
                    "total_img_coverage": round(total_img_cov, 3),
                    "drawings": drawings_cnt,
                    "tables": len(tables_md),
                    "embedded_images": emb_count,
                })
            else:
                zoom = th.pdf_render_dpi / 72.0
                max_side = max(pw, ph)
                if max_side * zoom > th.pdf_render_max_dim:
                    zoom = th.pdf_render_max_dim / max(1.0, max_side)
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                png_bytes = pix.tobytes("png")
                img_idx = len(res.images_to_route)
                res.images_to_route.append(ExtractedImage(
                    data=png_bytes,
                    mime="image/png",
                    label=f"{filename}#p{page_num}",
                    width=int(pix.width),
                    height=int(pix.height),
                    page_num=page_num,
                    is_scanned_page=True,
                    position_note=f"第 {page_num}/{total_pages} 页（整页扫描）",
                ))
                res.content_flow.append({"type": "image_ref", "index": img_idx})
                res.page_stats.append({
                    "page": page_num,
                    "route": "rendered_scan_page",
                    "backend": "pymupdf",
                    "text_chars": text_chars,
                    "gibberish_ratio": round(gib, 4),
                    "total_img_coverage": round(total_img_cov, 3),
                    "rendered_size": [int(pix.width), int(pix.height)],
                })
    finally:
        doc.close()
    return res


def parse_pdf_native(data: bytes, filename: str, cfg: DocRouterConfig) -> NativeParseResult:
    be = cfg.pdf_backend
    if be == "pypdfium2":
        return _parse_pdf_pypdfium2(data, filename, cfg)
    if be == "pdfplumber":
        return _parse_pdf_pdfplumber(data, filename, cfg)
    if be == "pymupdf":
        return _parse_pdf_pymupdf(data, filename, cfg)
    # "auto": prefer permissive Apache-2.0/BSD pypdfium2 first, then MIT pdfplumber, then optional pymupdf
    if pdfium is not None:
        return _parse_pdf_pypdfium2(data, filename, cfg)
    try:
        return _parse_pdf_pdfplumber(data, filename, cfg)
    except ImportError:
        pass
    return _parse_pdf_pymupdf(data, filename, cfg)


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
            data=nbytes, mime=mime, label=label, width=iw, height=ih, position_note=pos_note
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
            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= cfg.xlsx_max_rows_per_sheet:
                    truncated_rows = True
                    break
                sliced = list(row[: cfg.xlsx_max_cols_per_sheet])
                if any(c is not None and str(c).strip() != "" for c in sliced):
                    rows.append(sliced)
            md = rows_to_markdown_table(rows)
            if md:
                sec = f"#### 工作表：{ws.title}\n\n{md}"
                if truncated_rows:
                    sec += f"\n\n*(注：工作表 `{ws.title}` 超过 {cfg.xlsx_max_rows_per_sheet} 行，已截断前 {cfg.xlsx_max_rows_per_sheet} 行)*"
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
                    data=nbytes, mime=mime, label=label, width=iw, height=ih, position_note=pos_note
                ))
                parts.append(f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]")
                res.content_flow.append({"type": "image_ref", "index": img_idx})
            sheet_stats.append({"sheet": ws.title, "rows": len(rows), "truncated": truncated_rows})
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
                img_idx = len(res.images_to_route)
                res.images_to_route.append(ExtractedImage(
                    data=nbytes, mime=mime, label=label, width=iw, height=ih,
                    page_num=s_idx, bbox_norm=bbox_norm, position_note=pos_note,
                ))
                s_lines.append(f"> [原位插图 `{label}` · {pos_note} · {iw}×{ih}]")
                res.content_flow.append({"type": "image_ref", "index": img_idx})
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
    if safe_kind in ("csv", "tsv"):
        delim = "\t" if safe_kind == "tsv" else ","
        rows = list(islice(csv.reader(io.StringIO(text), delimiter=delim), 400))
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
    sec = f"### {filename}\n\n{body}"
    res.markdown_sections.append(sec)
    res.content_flow.append({"type": "text", "text": sec})
    res.page_stats.append({"route": f"native_{safe_kind}", "chars": len(text), "truncated": truncated})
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


def parse_document_native(data: bytes, filename: str, mime: str, cfg: DocRouterConfig) -> NativeParseResult:
    kind = detect_file_kind(filename, mime, data)
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if kind == "pdf":
        return parse_pdf_native(data, filename, cfg)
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
            data=nbytes, mime=nmime, label=filename or "image", width=w, height=h
        ))
        res.content_flow.append({"type": "image_ref", "index": 0})
        return res
    raise ValueError(f"Unsupported file format: filename={filename!r} mime={mime!r}")
