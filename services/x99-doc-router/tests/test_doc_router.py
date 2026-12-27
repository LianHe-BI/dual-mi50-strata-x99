"""Comprehensive offline + ASGI test suite for x99-doc-router.

Runs on x99-ts with full 4-API socket airgap enforcement (`connect`, `connect_ex`, `sendto`, `getaddrinfo`),
self-contained fixture generation (no external dependency on /tmp), real ONNX end-to-end validation,
and full HTTP/SSE/security/error regression coverage for app.py.
"""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

import cv2
import httpx
import numpy as np
from PIL import Image, ImageDraw
import pypdfium2 as pdfium
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as rl_canvas
from docx import Document as DocxDocument
from openpyxl import Workbook
from pptx import Presentation

SVC_DIR = Path(__file__).resolve().parent.parent
if str(SVC_DIR) not in sys.path:
    sys.path.insert(0, str(SVC_DIR))

from app import _idle_unload_loop, create_app
from config import DocRouterConfig, RouterThresholds
from engines import OfflineEnginePool
from image_preprocess import ImageQualityMetrics, merge_figure_and_caption_boxes
import native_parsers
from native_parsers import ExtractedImage, detect_file_kind
from openai_proxy import rewrite_inference_payload
from router import DocRouter, decide_tier2_route, infer_prompt_intent


BENCH_DIR = Path("/tmp/x99_doc_bench")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", ""})


def _ensure_cjk_cid_font() -> str:
    font_name = "STSong-Light"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))
    return font_name


def _build_self_contained_fixtures(dst: Path) -> Path:
    """Create deterministic local test fixtures using 100% permissive libraries (zero PyMuPDF/AGPL)."""
    dst.mkdir(parents=True, exist_ok=True)
    cjk_font = _ensure_cjk_cid_font()
    # 1. Digital paper PDF with embedded chart PNG
    chart_img = np.full((300, 480, 3), 250, dtype=np.uint8)
    cv2.rectangle(chart_img, (40, 30), (440, 260), (60, 60, 60), 2)
    cv2.line(chart_img, (60, 240), (420, 70), (200, 50, 40), 4)
    cv2.line(chart_img, (60, 210), (420, 120), (40, 60, 210), 4)
    _, chart_png = cv2.imencode(".png", chart_img)
    chart_bytes = chart_png.tobytes()

    pdf_path = dst / "01_digital_paper.pdf"
    if not pdf_path.is_file():
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(595, 842))
        c.setFont(cjk_font, 16)
        c.drawString(48, 842 - 60, "双路 MI50 离线部署实测报告")
        c.setFont(cjk_font, 11)
        c.drawString(
            48, 842 - 100,
            "10,240 专家全驻留双路 32GB HBM2 显存，四路聚合吞吐 435.4 tok/s，参考机全二手散件实装约 2500 元。",
        )
        c.drawString(
            48, 842 - 130,
            "本页为纯数字排版文本型 PDF，正文超过阈值且无乱码，应直接走 Tier 0 原生文本提取并抽取内嵌图表。",
        )
        c.drawImage(ImageReader(io.BytesIO(chart_bytes)), 60, 842 - 460, width=420, height=240)
        c.showPage()
        c.save()
        pdf_path.write_bytes(buf.getvalue())

    # 2. Scanned 2-column paper PNG with table + RGB chart + caption (rendered via Apache-2.0 pypdfium2)
    scan_path = dst / "02_scanned_paper_2col.png"
    if not scan_path.is_file():
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(595, 842))
        c.setFont(cjk_font, 16)
        c.drawString(42, 842 - 48, "双路 MI50 离线文档解构与自适应视觉路由基准")
        c.setFont(cjk_font, 12)
        c.drawString(42, 842 - 74, "1. 引言与系统约束")
        left_lines = [
            "针对 X99 Haswell 平台纯 CPU 视觉编码在高清",
            "多栏论文上的像素压缩问题，本系统采用三级路由",
            "策略。高密图文扫描页进入离线版面分析、双通道",
            "去噪与单次 OCR 提取，避免小字发糊与错序。",
            "纯文本请求零缓冲直通上游引擎，时延低于 2 毫秒。",
            "参考机实装 64GB DDR3 内存，服务受限 2GB 上限。",
            "所有权重均固化至本地磁盘并通过 SHA-256 校验。",
        ]
        c.setFont(cjk_font, 9.5)
        y = 98
        for ln in left_lines * 3:
            c.drawString(42, 842 - y, ln)
            y += 16
        # Simple grid table on left bottom
        ty0 = 470
        rows = [
            ["样本类型", "路由决策", "单页耗时"],
            ["双栏论文页", "pipeline_ocr", "2.15 秒"],
            ["翻拍噪点页", "dual_channel", "2.48 秒"],
            ["暗色IDE截图", "direct_vlm", "1.12 秒"],
        ]
        c.setStrokeColorRGB(0.2, 0.2, 0.2)
        c.setLineWidth(0.8)
        c.setFont(cjk_font, 8.5)
        for r_i, row in enumerate(rows):
            ry_bot = 842 - (ty0 + (r_i + 1) * 26)
            c.rect(42, ry_bot, 240, 26, stroke=1, fill=0)
            for c_i, cell in enumerate(row):
                cx = 42 + c_i * 80
                c.line(cx, ry_bot, cx, ry_bot + 26)
                c.drawString(cx + 5, ry_bot + 9, cell)
        # Right column Section 3 + chart
        c.setFont(cjk_font, 12)
        c.drawString(310, 842 - 74, "3. 参考机实测与图表分析")
        right_lines = [
            "在 E5-2698B v3 上使用 ONNX Runtime 8 线程，",
            "三引擎常驻总内存稳定在 489 至 680 MiB 之间，",
            "远低于 systemd 设定的 MemoryMax 2G 红线。",
            "四路并发解码吞吐达到 435.4 tok/s，350K 会话",
            "溢写盘回读耗时 5.67 秒，全程保持零显存占用。",
        ]
        c.setFont(cjk_font, 9.5)
        y = 98
        for ln in right_lines * 2:
            c.drawString(310, 842 - y, ln)
            y += 16
        c.drawImage(ImageReader(io.BytesIO(chart_bytes)), 310, 842 - 480, width=245, height=180)
        c.setFont(cjk_font, 9)
        c.drawString(320, 842 - 502, "图 1：双路 MI50 吞吐与延迟实测折线图")
        c.showPage()
        c.save()
        pdoc = pdfium.PdfDocument(buf.getvalue())
        try:
            pdoc[0].render(scale=200.0 / 72.0).to_pil().save(str(scan_path), format="PNG")
        finally:
            pdoc.close()

    # 3. Degraded rotated + uneven shadow + impulse noise photo
    deg_path = dst / "03_degraded_photo_paper.png"
    if not deg_path.is_file():
        img = cv2.imread(str(scan_path))
        h, w = img.shape[:2]
        M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), -4.2, 0.96)
        rot = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_CUBIC, borderValue=(225, 222, 215))
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        illum = 0.62 + 0.38 * (1.0 - 0.65 * (xx / w) - 0.35 * (yy / h))
        sh = np.clip(rot.astype(np.float32) * illum[:, :, None], 0, 255).astype(np.uint8)
        rng = np.random.default_rng(42)
        sp = rng.random((h, w))
        sh[sp < 0.004] = 0
        sh[sp > 0.996] = 255
        cv2.imwrite(str(deg_path), sh)

    # 4. Dark IDE / dashboard screenshots
    for fn, w, h in (("04_dark_ide_1080p.png", 1920, 1080), ("monitor-dashboard.png", 1600, 1000)):
        fp = dst / fn
        if not fp.is_file():
            im = Image.new("RGB", (w, h), (18, 22, 30))
            dr = ImageDraw.Draw(im)
            dr.rectangle([40, 40, w - 40, 110], fill=(28, 34, 46), outline=(55, 65, 85))
            dr.rectangle([40, 140, w // 3, h - 60], fill=(24, 29, 40))
            dr.rectangle([w // 3 + 20, 140, w - 40, h - 60], fill=(20, 24, 34))
            dr.text((70, 65), "x99-monitor :: GPU0 32C  GPU1 34C  435.4 tok/s", fill=(120, 220, 180))
            dr.text((w // 3 + 50, 200), "AssertionError: expected HTTP 200, got HTTP 503", fill=(240, 110, 110))
            im.save(str(fp))

    # 5. Small crisp 800x480 image
    small_path = dst / "05_small_800x480.png"
    if not small_path.is_file():
        im = Image.new("RGB", (800, 480), (248, 248, 248))
        dr = ImageDraw.Draw(im)
        dr.rectangle([30, 30, 770, 450], outline=(60, 90, 180), width=4)
        dr.text((60, 120), "Small Crisp UI Card 800x480", fill=(20, 20, 20))
        im.save(str(small_path))

    # 6. Pure landscape diagram / chart
    for fn in ("x99-dual-route-arch.png", "perf-qwen4-35b.png"):
        fp = dst / fn
        if not fp.is_file():
            im = np.full((684, 1400, 3), 246, dtype=np.uint8)
            cv2.rectangle(im, (80, 120), (420, 560), (210, 110, 40), 4)
            cv2.rectangle(im, (540, 120), (880, 560), (40, 160, 90), 4)
            cv2.rectangle(im, (980, 120), (1320, 560), (50, 80, 200), 4)
            cv2.arrowedLine(im, (420, 340), (540, 340), (40, 40, 40), 4)
            cv2.arrowedLine(im, (880, 340), (980, 340), (40, 40, 40), 4)
            cv2.imwrite(str(fp), im)

    # 7. Office files: DOCX, XLSX, PPTX
    docx_path = dst / "07_sample.docx"
    if not docx_path.is_file():
        d = DocxDocument()
        d.add_heading("双路 MI50 压测纪要", level=1)
        d.add_paragraph("四路并发实测达到 435.4 tok/s。")
        tbl = d.add_table(rows=2, cols=2)
        tbl.cell(0, 0).text = "指标"
        tbl.cell(0, 1).text = "实测值"
        tbl.cell(1, 0).text = "四路聚合"
        tbl.cell(1, 1).text = "435.4 tok/s"
        d.save(str(docx_path))

    xlsx_path = dst / "07_sample.xlsx"
    if not xlsx_path.is_file():
        wb = Workbook()
        ws = wb.active
        ws.title = "Bench"
        ws.append(["Model", "Throughput"])
        ws.append(["Qwen4-35B-A3B v2.2.4", 435.4])
        wb.save(str(xlsx_path))
        wb.close()

    pptx_path = dst / "07_sample.pptx"
    if not pptx_path.is_file():
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "双路 MI50 离线架构概览"
        slide.placeholders[1].text = "CPU 离线文档解构 + 双 MI50 4x512K 推理"
        prs.save(str(pptx_path))

    return dst


class _StubPool:
    """Zero-model stub pool for fast isolated ASGI & edge-case tests."""
    def __init__(self):
        self.manifest_verified = True
        self.unloaded_calls = 0

    def loaded_engines(self) -> list[str]:
        return []

    def rss_mib(self) -> float:
        return 120.0

    def maybe_unload_idle(self) -> bool:
        self.unloaded_calls += 1
        return False


class TestAirgappedDocRouter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Strictly block ALL non-loopback network calls across ALL 4 socket APIs!
        cls._orig_connect = socket.socket.connect
        cls._orig_connect_ex = socket.socket.connect_ex
        cls._orig_sendto = socket.socket.sendto
        cls._orig_getaddrinfo = socket.getaddrinfo

        def _check_addr(address):
            if isinstance(address, tuple) and address:
                host = str(address[0])
                if host not in _LOOPBACK_HOSTS:
                    raise PermissionError(f"AIRGAP VIOLATION: outbound socket to {address!r}")

        def _airgap_connect(sock_self, address):
            _check_addr(address)
            return cls._orig_connect(sock_self, address)

        def _airgap_connect_ex(sock_self, address):
            _check_addr(address)
            return cls._orig_connect_ex(sock_self, address)

        def _airgap_sendto(sock_self, data, *args):
            if args:
                _check_addr(args[-1])
            return cls._orig_sendto(sock_self, data, *args)

        def _airgap_getaddrinfo(host, port, *args, **kwargs):
            if host is not None and str(host) not in _LOOPBACK_HOSTS:
                raise PermissionError(f"AIRGAP VIOLATION: DNS lookup for {host!r}")
            return cls._orig_getaddrinfo(host, port, *args, **kwargs)

        socket.socket.connect = _airgap_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = _airgap_connect_ex  # type: ignore[method-assign]
        socket.socket.sendto = _airgap_sendto  # type: ignore[method-assign]
        socket.getaddrinfo = _airgap_getaddrinfo  # type: ignore[assignment]

        cls._tmp_dir_obj = None
        if BENCH_DIR.is_dir() and (BENCH_DIR / "02_scanned_paper_2col.png").is_file():
            cls.fixtures = BENCH_DIR
        else:
            cls._tmp_dir_obj = tempfile.TemporaryDirectory(prefix="x99_doc_test_")
            cls.fixtures = _build_self_contained_fixtures(Path(cls._tmp_dir_obj.name))

        cls.cfg = DocRouterConfig.load(SVC_DIR / "config.json")
        cls.pool = OfflineEnginePool(cls.cfg)
        cls.router = DocRouter(cls.cfg, cls.pool)

    @classmethod
    def tearDownClass(cls):
        socket.socket.connect = cls._orig_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = cls._orig_connect_ex  # type: ignore[method-assign]
        socket.socket.sendto = cls._orig_sendto  # type: ignore[method-assign]
        socket.getaddrinfo = cls._orig_getaddrinfo  # type: ignore[assignment]
        if cls._tmp_dir_obj is not None:
            cls._tmp_dir_obj.cleanup()

    def test_01_native_digital_pdf_and_manifest_verified(self):
        self.assertTrue(self.pool.manifest_verified)
        data = (self.fixtures / "01_digital_paper.pdf").read_bytes()
        res = self.router.route_document(data, "01_digital_paper.pdf", "application/pdf")
        self.assertEqual(res.file_kind, "pdf")
        self.assertIn("native", res.primary_route)
        self.assertIn("双路 MI50", res.markdown)
        self.assertIn("10,240", res.markdown)
        self.assertEqual(res.page_stats[0]["route"], "native_pdf")
        self.assertGreaterEqual(len(res.images_for_vlm), 1)

    def test_02_scanned_2col_paper_pipeline_order_table_and_chart_crop(self):
        data = (self.fixtures / "02_scanned_paper_2col.png").read_bytes()
        res = self.router.route_document(data, "02_scanned_paper_2col.png", "image/png")
        self.assertEqual(res.primary_route, "pipeline_ocr")
        self.assertFalse(res.items[0]["features"]["needs_dual_channel"])
        self.assertEqual(res.items[0]["reason"], "dense_document_or_table")
        idx_s1 = res.markdown.find("引言")
        idx_s3 = res.markdown.find("参考机实测")
        self.assertGreater(idx_s1, -1, "Missing Section 1 left-column text")
        self.assertGreater(idx_s3, -1, "Missing Section 3 right-column text")
        self.assertLess(idx_s1, idx_s3, "Multi-column reading order was interleaved!")
        self.assertIn("| --- |", res.markdown)
        self.assertIn("双栏论文页", res.markdown)
        self.assertEqual(len(res.images_for_vlm), 1)
        self.assertEqual(res.images_for_vlm[0]["source"], "chart_crop")
        self.assertIn("图", res.markdown)
        res2 = self.router.route_document(data, "02_scanned_paper_2col.png", "image/png")
        self.assertTrue(res2.cache_hit)
        self.assertLess(res2.total_ms, 250.0)

    def test_03_degraded_noisy_skewed_photo_dual_channel_clean_color_crop(self):
        data = (self.fixtures / "03_degraded_photo_paper.png").read_bytes()
        res = self.router.route_document(data, "03_degraded_photo_paper.png", "image/png")
        self.assertEqual(res.primary_route, "pipeline_ocr")
        feat = res.items[0]["features"]
        self.assertTrue(feat["needs_dual_channel"])
        self.assertGreater(abs(feat["skew_deg"]), 2.5)
        self.assertGreaterEqual(feat["ocr_mean_conf"], 0.85)
        chart_imgs = [im for im in res.images_for_vlm if im["source"] == "chart_crop"]
        self.assertGreaterEqual(len(chart_imgs), 1)
        b64_part = chart_imgs[0]["data_url"].split(",", 1)[1]
        crop_bgr = cv2.imdecode(np.frombuffer(base64.b64decode(b64_part), np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(crop_bgr)
        rb_diff = np.abs(crop_bgr[:, :, 0].astype(np.float32) - crop_bgr[:, :, 2].astype(np.float32))
        self.assertGreater(float(np.percentile(rb_diff, 99)), 25.0, "Chart crop lost RGB color!")

    def test_04_dark_ui_and_ide_screenshots_go_direct_vlm(self):
        for fn in ("monitor-dashboard.png", "04_dark_ide_1080p.png"):
            data = (self.fixtures / fn).read_bytes()
            res = self.router.route_document(data, fn, "image/png")
            self.assertEqual(res.primary_route, "direct_vlm", f"{fn} should go direct_vlm, got {res.items}")
            self.assertEqual(res.items[0]["reason"], "dark_ui_screenshot")
            self.assertEqual(len(res.images_for_vlm), 1)
            self.assertEqual(res.markdown, "")

    def test_05_small_800x480_tier1_zero_model_fastpath(self):
        data = (self.fixtures / "05_small_800x480.png").read_bytes()
        res = self.router.route_document(data, "05_small_800x480.png", "image/png")
        self.assertEqual(res.primary_route, "direct_vlm")
        self.assertEqual(res.items[0]["reason"], "tier1_small_crisp_image")
        self.assertNotIn("layout", res.items[0]["timings_ms"])

    def test_06_pure_diagrams_and_charts_go_direct_vlm(self):
        for fn in ("x99-dual-route-arch.png", "perf-qwen4-35b.png"):
            data = (self.fixtures / fn).read_bytes()
            res = self.router.route_document(data, fn, "image/png")
            self.assertEqual(res.primary_route, "direct_vlm", f"{fn} should go direct_vlm, got {res.items}")
            self.assertIn(
                res.items[0]["reason"],
                ("diagram_or_slide", "sparse_non_document", "figure_dominant"),
            )

    def test_07_office_docx_xlsx_pptx_csv_html_json_and_cache_key_isolation(self):
        docx_res = self.router.route_document((self.fixtures / "07_sample.docx").read_bytes(), "07_sample.docx")
        self.assertEqual(docx_res.file_kind, "docx")
        self.assertIn("native", docx_res.primary_route)
        self.assertIn("435.4 tok/s", docx_res.markdown)
        self.assertIn("| --- |", docx_res.markdown)

        xlsx_res = self.router.route_document((self.fixtures / "07_sample.xlsx").read_bytes(), "07_sample.xlsx")
        self.assertEqual(xlsx_res.file_kind, "xlsx")
        self.assertIn("native", xlsx_res.primary_route)
        self.assertIn("Qwen4-35B-A3B v2.2.4", xlsx_res.markdown)
        self.assertIn("| --- |", xlsx_res.markdown)

        pptx_res = self.router.route_document((self.fixtures / "07_sample.pptx").read_bytes(), "07_sample.pptx")
        self.assertEqual(pptx_res.file_kind, "pptx")
        self.assertIn("native", pptx_res.primary_route)
        self.assertIn("#### Slide 1", pptx_res.markdown)
        self.assertIn("双路 MI50 离线架构概览", pptx_res.markdown)

        # P2-4: identical bytes uploaded as .txt then .csv must NOT collide in LRU cache
        same_bytes = b"k,v\na,1\nb,2\n"
        txt_res = self.router.route_document(same_bytes, "data.txt", "text/plain")
        csv_res = self.router.route_document(same_bytes, "data.csv", "text/csv")
        self.assertEqual(txt_res.primary_route, "native_txt")
        self.assertEqual(csv_res.primary_route, "native_csv")
        self.assertFalse(csv_res.cache_hit)
        self.assertIn("| a | 1 |", csv_res.markdown)

        # P2-5: extensionless application/json + strict RIFF WEBP check (WAV must NOT be detected as image)
        json_res = self.router.route_document(b'{"a":1}', "blob", "application/json")
        self.assertEqual(json_res.primary_route, "native_json")
        self.assertIn("```json", json_res.markdown)
        self.assertEqual(detect_file_kind("sound.wav", "application/octet-stream", b"RIFF\x24\x00\x00\x00WAVEfmt "), "unknown")

        html_res = self.router.route_document(b"<html><body><h1>Title</h1><p>Hello</p><script>x=1</script></body></html>", "p.html", "text/html")
        self.assertIn("Hello", html_res.markdown)
        self.assertNotIn("x=1", html_res.markdown)

    def test_08_real_multi_crop_inversion_guard_and_tier3_empty_ocr_fallback(self):
        # P1-1 regression: REAL merge_figure_and_caption_boxes MUST preserve all 4+ clusters for Tier-2 guard!
        th = self.cfg.thresholds
        four_figs = [
            [100.0, 100.0, 750.0, 750.0],
            [950.0, 100.0, 1600.0, 750.0],
            [100.0, 1050.0, 750.0, 1700.0],
            [950.0, 1050.0, 1600.0, 1700.0],
        ]
        merged = merge_figure_and_caption_boxes(four_figs, ["chart"] * 4, 1800, 1850, th)
        self.assertEqual(len(merged), 4, "merge_figure_and_caption_boxes truncated before Tier-2 guard!")
        q = ImageQualityMetrics(1800, 1850, 3_330_000, 0.97, 240.0, 5.0, 1000.0, 0.0, 0.0, False)
        lf = {
            "box_count": 6, "mean_conf": 0.80, "figure_area_ratio": 0.58,
            "doc_text_area_ratio": 0.12, "doc_title_count": 0, "table_count": 0,
            "formula_count": 0, "text_box_count": 2, "min_text_h_ratio": 0.03,
        }
        route, reason = decide_tier2_route(q, lf, merged_crop_count=len(merged), batch_size=1, th=th)
        self.assertEqual(route, "direct_vlm")
        self.assertEqual(reason, "multi_crop_inversion_guard")

        # Multi-figure academic page (2 stacked figures + captions on high-res page) -> pipeline_ocr
        lf_2fig = {
            "box_count": 9, "mean_conf": 0.86, "figure_area_ratio": 0.33,
            "doc_text_area_ratio": 0.16, "doc_title_count": 0, "table_count": 0,
            "formula_count": 0, "text_box_count": 1, "min_text_h_ratio": 0.017,
        }
        route_2f, reason_2f = decide_tier2_route(q, lf_2fig, merged_crop_count=2, batch_size=1, th=th)
        self.assertEqual(route_2f, "pipeline_ocr")
        self.assertEqual(reason_2f, "multi_figure_academic_page")

        # Collapsed SLANetPlus table coverage (< 0.85 placed OCR lines) MUST return None to trigger lossless table_fallback!
        class _DummyTableRes:
            cell_bboxes = [np.array([[[0, 0], [100, 0], [100, 40], [0, 40]], [[0, 45], [100, 45], [100, 85], [0, 85]]], dtype=np.float32)]
            logic_points = [np.array([[0, 0, 0, 0], [1, 1, 0, 0]], dtype=np.int32)]

        orig_get_table = self.pool._get_table
        try:
            self.pool._get_table = lambda: (lambda crop: _DummyTableRes())  # type: ignore[method-assign]
            # 6 OCR tokens, but 4 sit in x=[200..300] (missed column!) -> coverage = 2/6 = 0.33 < 0.85 -> must return None
            rel_ocr = [
                ((10.0, 5.0, 80.0, 30.0), "Row1", 0.99),
                ((10.0, 50.0, 80.0, 75.0), "Row2", 0.99),
                ((200.0, 5.0, 290.0, 30.0), "+14.20", 0.99),
                ((200.0, 50.0, 290.0, 75.0), "+11.85", 0.99),
                ((320.0, 5.0, 410.0, 30.0), "+28.40", 0.99),
                ((320.0, 50.0, 410.0, 75.0), "+19.60", 0.99),
            ]
            tbl_md, _ = self.pool.run_table_markdown(np.full((100, 450, 3), 255, dtype=np.uint8), rel_ocr)
            self.assertIsNone(tbl_md, "Partial SLANetPlus table with dropped columns must return None!")
        finally:
            self.pool._get_table = orig_get_table  # type: ignore[method-assign]

        # P1-8 regression: table engine exception falls back cleanly AND resizes oversized table crop <= max_crop_dim!
        class _HugeTableFailPool(_StubPool):
            def run_layout(self, img_bgr):
                return (
                    [[20.0, 20.0, 1500.0, 1500.0]],
                    ["table"],
                    [0.95],
                    1.0,
                )

            def run_ocr(self, img_bgr):
                return (
                    [np.array([[40, 40], [200, 40], [200, 70], [40, 70]], dtype=np.float32)],
                    ["HeaderCell 1234567890123456"],
                    [0.95],
                    1.0,
                )

            def run_table_markdown(self, table_crop_bgr, rel_ocr_items):
                raise RuntimeError("simulated SLANetPlus crash")

        big_img = np.full((1600, 1600, 3), 245, dtype=np.uint8)
        _, big_png = cv2.imencode(".png", big_img)
        r_tbl = DocRouter(self.cfg, _HugeTableFailPool())  # type: ignore[arg-type]
        rr_tbl = r_tbl.route_image(ExtractedImage(big_png.tobytes(), "image/png", "big_tbl.png", 1600, 1600), mode="pipeline")
        self.assertEqual(rr_tbl.route, "pipeline_ocr")
        self.assertEqual(len(rr_tbl.crops), 1)
        self.assertLessEqual(max(rr_tbl.crops[0]["width"], rr_tbl.crops[0]["height"]), th.max_crop_dim)
        self.assertIn("原位表格原图", rr_tbl.markdown)

        # P1-2 regression: empty OCR on a dense page WITH chart + failed table placeholders MUST trigger fallback_vlm!
        class _EmptyOcrPool(_StubPool):
            def run_layout(self, img_bgr):
                return (
                    [[60.0, 60.0, 900.0, 500.0], [60.0, 550.0, 900.0, 1000.0], [60.0, 1050.0, 900.0, 1500.0]],
                    ["text", "chart", "table"],
                    [0.9, 0.9, 0.9],
                    1.0,
                )

            def run_ocr(self, img_bgr):
                return [], [], [], 1.0

            def run_table_markdown(self, table_crop_bgr, rel_ocr_items):
                raise RuntimeError("simulated table engine crash")

        img = np.full((1600, 1000, 3), 245, dtype=np.uint8)
        _, png = cv2.imencode(".png", img)
        r_empty = DocRouter(self.cfg, _EmptyOcrPool())  # type: ignore[arg-type]
        rr = r_empty.route_image(ExtractedImage(png.tobytes(), "image/png", "blank_ocr.png", 1000, 1600), mode="pipeline")
        self.assertEqual(rr.route, "fallback_vlm")
        self.assertEqual(rr.reason, "tier3_empty_ocr_on_doc")
        self.assertTrue(rr.keep_original_image)
        self.assertEqual(rr.features["ocr_chars"], 0)

    def test_09_p0_header_safety_p1_proxy_rewrites_and_malformed_inputs(self):
        # P0-1: Chinese extension + CRLF filename MUST produce pure ASCII single-line X-Doc-Router-Decision!
        for bad_name in ("说明.初稿", "evil.txt\r\nX-Injected: yes"):
            body = {
                "model": "qwen4-35b-a3b-doc",
                "messages": [{
                    "role": "user",
                    "content": [
                        {
                            "type": "file",
                            "file": {
                                "filename": bad_name,
                                "file_data": f"data:text/plain;base64,{base64.b64encode(b'hello').decode('ascii')}",
                            },
                        },
                        {"type": "text", "text": "读一下"},
                    ],
                }],
            }
            _, hdr = rewrite_inference_payload(body, "/v1/chat/completions", None, self.router, self.cfg)
            val = hdr["X-Doc-Router-Decision"]
            val.encode("ascii")  # Must never fail latin-1/ASCII encoding
            self.assertNotIn("\r", val)
            self.assertNotIn("\n", val)
            self.assertEqual(val, "native_text")

        # P1-5: corrupted base64 + non-list messages/input must NOT crash!
        bad_b64_body = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!NOT_BASE64!!!"}},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": 12345}},
                ],
            }],
        }
        rew_bad, _ = rewrite_inference_payload(bad_b64_body, "/v1/chat/completions", None, self.router, self.cfg)
        self.assertEqual(len(rew_bad["messages"][0]["content"]), 2)

        nonlist_body = {"model": "qwen4-35b-a3b-doc", "messages": 123, "input": "plain string input"}
        rew_nl, hdr_nl = rewrite_inference_payload(nonlist_body, "/v1/responses", None, self.router, self.cfg)
        self.assertEqual(hdr_nl["X-Doc-Router-Decision"], "text_passthrough")
        self.assertEqual(rew_nl["model"], "qwen4-35b-a3b")

        # P1-6: Anthropic non-PDF text/csv document without extension in title -> native_csv (NOT image!)
        csv_b64 = base64.b64encode(b"col1,col2\nx,42\n").decode("ascii")
        ant_csv = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "document", "title": "季度报表", "source": {"type": "base64", "media_type": "text/csv", "data": csv_b64}},
                ],
            }],
        }
        rew_csv, hdr_csv = rewrite_inference_payload(ant_csv, "/v1/messages", None, self.router, self.cfg)
        self.assertEqual(hdr_csv["X-Doc-Router-Decision"], "native_csv")
        self.assertTrue(any("| x | 42 |" in p.get("text", "") for p in rew_csv["messages"][0]["content"]))

        # P1-6: /v1/responses prompt intent ("逐字提取") overrides small-image Tier-1 -> pipeline_ocr
        small_b64 = base64.b64encode((self.fixtures / "05_small_800x480.png").read_bytes()).decode("ascii")
        resp_body = {
            "model": "qwen4-35b-a3b-doc",
            "input": [{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "请逐字提取图中全部文字"},
                    {"type": "input_image", "image_url": f"data:image/png;base64,{small_b64}"},
                ],
            }],
        }
        _, hdr_resp = rewrite_inference_payload(resp_body, "/v1/responses", None, self.router, self.cfg)
        self.assertIn(hdr_resp["X-Doc-Router-Decision"], ("pipeline_ocr", "fallback_vlm"))

    def test_10_p1_3_p1_4_p1_9_p2_1_config_pool_and_cache_bounds(self):
        # P2-5: reject non-loopback upstream_url
        with self.assertRaises(ValueError):
            DocRouterConfig(upstream_url="http://example.com:8080")
        # P1-9: reject openvino without explicit local ocr_rec_keys_path
        with self.assertRaises(ValueError):
            DocRouterConfig(engine_backend="openvino", ocr_rec_keys_path=None)

        # P2-1: MANIFEST.json SHA-256 mismatch MUST fail startup (default ocr_use_cls=False needs 4 active models)
        with tempfile.TemporaryDirectory(prefix="x99_bad_manifest_") as td:
            td_p = Path(td)
            for rel in (
                "layout/pp_doc_layoutv3.onnx",
                "table/slanet-plus.onnx",
                "ocr/ppocrv5_det_mobile.onnx",
                "ocr/ppocrv5_rec_mobile.onnx",
            ):
                p = td_p / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"0" * 2048)
            bad_manifest = {"models": {"layout/pp_doc_layoutv3.onnx": {"sha256": "deadbeef"}}}
            (td_p / "MANIFEST.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
            bad_cfg = DocRouterConfig(model_root=str(td_p), verify_manifest_sha256=True)
            with self.assertRaises(ValueError):
                OfflineEnginePool(bad_cfg)

        # P1-3: maybe_unload_idle MUST refuse unload while _active_infers > 0
        orig_idle = self.pool.cfg.idle_unload_s
        try:
            self.pool.cfg.idle_unload_s = 1
            self.pool._begin_infer()
            self.pool._last_used = time.monotonic() - 100.0
            self.assertFalse(self.pool.maybe_unload_idle())
            self.pool._end_infer()
        finally:
            self.pool.cfg.idle_unload_s = orig_idle

        # P1-4: result_cache_max_bytes bounds cached bytes and clear_cache resets to 0
        small_cfg = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            result_cache_size=64,
            result_cache_max_bytes=12_000,
        )
        r_cap = DocRouter(small_cfg, _StubPool())  # type: ignore[arg-type]
        for i in range(6):
            payload = (f"doc-{i} " + "A" * 3500).encode("utf-8")
            r_cap.route_document(payload, f"d{i}.txt", "text/plain")
        st = r_cap.get_stats()
        self.assertLessEqual(st["result_cache_bytes"], 12_000)
        self.assertGreater(r_cap.clear_cache(), 0)
        self.assertEqual(r_cap.get_stats()["result_cache_bytes"], 0)

    def test_11_asgi_http_sse_413_502_504_content_encoding_and_dry_run_isolation(self):
        async def _run():
            seen_req_headers: list[dict[str, str]] = []
            mode_box = {"behavior": "ok_gzip"}

            def _mock_upstream(request: httpx.Request) -> httpx.Response:
                seen_req_headers.append(dict(request.headers))
                bh = mode_box["behavior"]
                if bh == "timeout":
                    raise httpx.ReadTimeout("upstream stalled")
                if bh == "connect_err":
                    raise httpx.ConnectError("refused")
                if bh == "sse":
                    body = b"data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n"
                    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
                raw_json = json.dumps({"id": "cmpl-1", "ok": True}).encode("utf-8")
                gz = gzip.compress(raw_json)
                return httpx.Response(
                    200,
                    content=gz,
                    headers={"content-type": "application/json", "content-encoding": "gzip"},
                )

            cfg_small = DocRouterConfig(
                model_root=self.cfg.model_root,
                verify_manifest_sha256=False,
                max_body_bytes=4096,
            )
            stub_pool = _StubPool()
            stub_router = DocRouter(cfg_small, stub_pool)  # type: ignore[arg-type]
            test_app = create_app(
                cfg=cfg_small,
                pool=stub_pool,  # type: ignore[arg-type]
                router=stub_router,
                http_transport=httpx.MockTransport(_mock_upstream),
            )

            async with test_app.router.lifespan_context(test_app):
                transport = httpx.ASGITransport(app=test_app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8095") as client:
                    # 1. /health exposes manifest_verified
                    rh = await client.get("/health")
                    self.assertEqual(rh.status_code, 200)
                    self.assertTrue(rh.json()["manifest_verified"])

                    # 2. P2-3: /v1/doc/route-preview (dry_run) MUST NOT mutate stats
                    before_st = (await client.get("/stats")).json()["stats"]
                    rprev = await client.post("/v1/doc/route-preview", json={
                        "filename": "note.txt",
                        "mime": "text/plain",
                        "file_base64": base64.b64encode(b"preview text").decode("ascii"),
                    })
                    self.assertEqual(rprev.status_code, 200)
                    after_st = (await client.get("/stats")).json()["stats"]
                    self.assertEqual(before_st["requests_total"], after_st["requests_total"])
                    self.assertEqual(before_st["native_extract"], after_st["native_extract"])

                    # 3. Valid multipart /v1/doc/parse AND bad multipart/JSON types -> 400 (not 500)
                    r_mp_ok = await client.post(
                        "/v1/doc/parse",
                        files={"file": ("sample.csv", b"a,b\n1,2\n", "text/csv")},
                    )
                    self.assertEqual(r_mp_ok.status_code, 200)
                    self.assertEqual(r_mp_ok.json()["primary_route"], "native_csv")
                    self.assertIn("| 1 | 2 |", r_mp_ok.json()["markdown"])

                    r400 = await client.post("/v1/doc/parse", json=["not", "a", "dict"])
                    self.assertEqual(r400.status_code, 400)
                    r400_mp = await client.post(
                        "/v1/doc/parse",
                        files={"file": (None, "not_a_file_upload")},
                    )
                    self.assertEqual(r400_mp.status_code, 400)

                    # 4. P1-4: Oversized proxy & /v1/doc/parse requests -> 413
                    r413 = await client.post("/v1/chat/completions", content=b"x" * 5000)
                    self.assertEqual(r413.status_code, 413)
                    r413_doc = await client.post("/v1/doc/parse", json={
                        "filename": "big.txt",
                        "mime": "text/plain",
                        "file_base64": base64.b64encode(b"B" * 5000).decode("ascii"),
                    })
                    self.assertEqual(r413_doc.status_code, 413)

                    # 4b. P0-1 end-to-end ASGI header encoding with Chinese extension & CRLF filename!
                    r_p0 = await client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "qwen4-35b-a3b-doc",
                            "messages": [{
                                "role": "user",
                                "content": [{
                                    "type": "file",
                                    "file": {
                                        "filename": "说明.初稿",
                                        "file_data": f"data:text/plain;base64,{base64.b64encode(b'hello').decode('ascii')}",
                                    },
                                }],
                            }],
                        },
                    )
                    self.assertEqual(r_p0.status_code, 200)
                    self.assertEqual(r_p0.headers.get("x-doc-router-decision"), "native_text")

                    # 5. P1-7: Gzip upstream response stripped of content-encoding (valid JSON, no double decode!)
                    # AND upstream request pins accept-encoding: identity
                    r_gz = await client.post(
                        "/v1/chat/completions",
                        headers={"Accept-Encoding": "gzip"},
                        json={"model": "qwen4-35b-a3b-doc", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(r_gz.status_code, 200)
                    self.assertNotIn("content-encoding", r_gz.headers)
                    self.assertEqual(r_gz.json()["ok"], True)
                    self.assertEqual(seen_req_headers[-1].get("accept-encoding"), "identity")

                    # 6. SSE stream passthrough
                    mode_box["behavior"] = "sse"
                    r_sse = await client.post(
                        "/v1/chat/completions",
                        json={"model": "qwen4-35b-a3b-doc", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(r_sse.status_code, 200)
                    self.assertIn("[DONE]", r_sse.text)
                    self.assertEqual(r_sse.headers.get("x-doc-router-decision"), "text_passthrough")

                    # 7. P1-7: Upstream timeout -> 504, connect error -> 502
                    mode_box["behavior"] = "timeout"
                    r504 = await client.post(
                        "/v1/chat/completions",
                        json={"model": "qwen4-35b-a3b-doc", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(r504.status_code, 504)

                    mode_box["behavior"] = "connect_err"
                    r502 = await client.post(
                        "/v1/chat/completions",
                        json={"model": "qwen4-35b-a3b-doc", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                    )
                    self.assertEqual(r502.status_code, 502)

                    # 8. P2-5: Non-JSON raw body preserves original Content-Type
                    mode_box["behavior"] = "ok_gzip"
                    await client.post(
                        "/v1/completions",
                        headers={"Content-Type": "text/plain"},
                        content=b"raw non-json",
                    )
                    self.assertEqual(seen_req_headers[-1].get("content-type"), "text/plain")

        asyncio.run(_run())

    def test_12_rss_within_plan_steady_state_budget(self):
        rss = self.pool.rss_mib()
        self.assertLessEqual(rss, 800.0, f"Full-stack RSS exceeds 800 MiB plan budget: {rss} MiB")

    def test_13_true_inline_text_image_interleaving_and_spatial_coordinates(self):
        # 1. Invalid pdf_backend rejected
        with self.assertRaises(ValueError):
            DocRouterConfig(pdf_backend="nonexistent_backend")

        # 2. Multi-page PDF with 2 unlabeled colored images (Page 1 top-left, Page 3 bottom-right) via ReportLab BSD
        red_im = np.full((260, 320, 3), (30, 30, 220), dtype=np.uint8)
        blue_im = np.full((260, 320, 3), (220, 60, 30), dtype=np.uint8)
        _, red_png = cv2.imencode(".png", red_im)
        _, blue_png = cv2.imencode(".png", blue_im)

        pdf_buf = io.BytesIO()
        c = rl_canvas.Canvas(pdf_buf, pagesize=(595, 842))
        c.setFont("Helvetica", 11)
        c.drawString(48, 842 - 50, "SECTION_ALPHA_BEFORE " + ("word " * 20))
        c.drawString(48, 842 - 68, "Alpha intro paragraph line two " + ("word " * 15))
        c.drawImage(ImageReader(io.BytesIO(red_png.tobytes())), 48, 842 - 290, width=232, height=170)
        c.drawString(48, 842 - 340, "SECTION_ALPHA_AFTER " + ("detail " * 18))
        c.showPage()

        c.setFont("Helvetica", 11)
        c.drawString(48, 842 - 80, "SECTION_BETA_TEXT_ONLY " + ("middle " * 20))
        c.drawString(48, 842 - 100, "Middle page pure text continuation " + ("middle " * 18))
        c.showPage()

        c.setFont("Helvetica", 11)
        c.drawString(48, 842 - 80, "SECTION_GAMMA_BEFORE " + ("gamma " * 20))
        c.drawString(48, 842 - 100, "Gamma top paragraph continuation " + ("gamma " * 15))
        c.drawImage(ImageReader(io.BytesIO(blue_png.tobytes())), 310, 842 - 720, width=230, height=200)
        c.drawString(48, 842 - 760, "SECTION_GAMMA_AFTER " + ("ending " * 18))
        c.showPage()
        c.save()
        pdf_bytes = pdf_buf.getvalue()

        res = self.router.route_document(pdf_bytes, "interleaved.pdf", "application/pdf")
        types = [b["type"] for b in res.ordered_blocks]
        # Must strictly interleave: text -> image(p1) -> text(p1_after+p2+p3_before) -> image(p3) -> text(p3_after)
        self.assertEqual(types, ["text", "image", "text", "image", "text"], f"Not interleaved: {types}")
        self.assertIn("SECTION_ALPHA_BEFORE", res.ordered_blocks[0]["text"])
        self.assertNotIn("SECTION_GAMMA_BEFORE", res.ordered_blocks[0]["text"])
        self.assertIn("左侧上部", res.ordered_blocks[0]["text"])
        self.assertEqual(res.ordered_blocks[1]["id"], "interleaved.pdf#p1_img1")
        self.assertIn("SECTION_ALPHA_AFTER", res.ordered_blocks[2]["text"])
        self.assertIn("SECTION_GAMMA_BEFORE", res.ordered_blocks[2]["text"])
        self.assertIn("右侧下部", res.ordered_blocks[2]["text"])
        self.assertEqual(res.ordered_blocks[3]["id"], "interleaved.pdf#p3_img1")
        self.assertIn("SECTION_GAMMA_AFTER", res.ordered_blocks[4]["text"])

        # Verify OpenAI proxy emits the exact interleaved content list (NOT all images dumped at end!)
        oai_pdf = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "file", "file": {"filename": "interleaved.pdf", "file_data": f"data:application/pdf;base64,{base64.b64encode(pdf_bytes).decode('ascii')}"}},
                    {"type": "text", "text": "Which image is in Alpha vs Gamma?"},
                ],
            }],
        }
        rew, _ = rewrite_inference_payload(oai_pdf, "/v1/chat/completions", None, self.router, self.cfg)
        ptypes = [p["type"] for p in rew["messages"][0]["content"]]
        self.assertEqual(ptypes, ["text", "image_url", "text", "image_url", "text", "text"])

        # 3. DOCX inline image placed strictly between Paragraph 1 and Paragraph 2
        docx_buf = io.BytesIO()
        d = DocxDocument()
        d.add_paragraph("DOCX_PARA_ONE")
        d.add_picture(io.BytesIO(red_png.tobytes()))
        d.add_paragraph("DOCX_PARA_TWO")
        # Also test image-only Word layout table -> MUST label "表格 1 内", NEVER "表格 0 内"!
        tbl = d.add_table(rows=1, cols=1)
        tbl.cell(0, 0).paragraphs[0].add_run().add_picture(io.BytesIO(blue_png.tobytes()))
        d.save(docx_buf)
        dres = self.router.route_document(docx_buf.getvalue(), "inline.docx")
        dtypes = [b["type"] for b in dres.ordered_blocks]
        self.assertEqual(dtypes, ["text", "image", "text", "image"])
        self.assertIn("DOCX_PARA_ONE", dres.ordered_blocks[0]["text"])
        self.assertIn("DOCX_PARA_TWO", dres.ordered_blocks[2]["text"])
        self.assertIn("表格 1 内", dres.markdown)
        self.assertNotIn("表格 0 内", dres.markdown)

    def test_14_permissive_pypdfium2_booktabs_grid_tables_and_zero_agpl(self):
        self.assertEqual(self.cfg.pdf_backend, "pypdfium2")
        cjk_font = _ensure_cjk_cid_font()

        # Build a 1-page PDF containing BOTH a 3-line booktabs table (with signed values) AND a 3x3 gridded table
        buf = io.BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=(595, 842))
        c.setFont(cjk_font, 12)
        c.drawString(48, 842 - 50, "Permissive PDFium Table Extraction Regression Benchmark " + ("ok " * 20))
        # Booktabs 3-line academic table (y_top=100, y_mid=124, y_bot=192)
        c.setLineWidth(1.5)
        c.line(60, 842 - 100, 520, 842 - 100)
        c.setLineWidth(0.8)
        c.line(60, 842 - 124, 520, 842 - 124)
        c.setLineWidth(1.5)
        c.line(60, 842 - 192, 520, 842 - 192)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(70, 842 - 116, "Benchmark Metric")
        c.drawString(260, 842 - 116, "Cold Delta (p)")
        c.drawString(400, 842 - 116, "Warm Delta (p)")
        c.setFont("Helvetica", 9)
        c.drawString(70, 842 - 144, "Cache latency delta")
        c.drawString(260, 842 - 144, "-12.5 (0.042)")
        c.drawString(400, 842 - 144, "-18.3 (0.011)")
        c.drawString(70, 842 - 172, "Queue wait delta")
        c.drawString(260, 842 - 172, "+41.2 (0.004)")
        c.drawString(400, 842 - 172, "+19.8 (0.085)")

        # Gridded 3x3 CJK table below (y=260..338)
        c.setLineWidth(0.8)
        c.setFont(cjk_font, 9)
        grows = [
            ["样本类型", "路由策略", "耗时"],
            ["双栏论文", "pipeline_ocr", "2.15s"],
            ["暗色截图", "direct_vlm", "1.12s"],
        ]
        for ri, row in enumerate(grows):
            yb = 842 - (260 + (ri + 1) * 26)
            c.rect(60, yb, 360, 26, stroke=1, fill=0)
            for ci, cell in enumerate(row):
                x = 60 + ci * 120
                c.line(x, yb, x, yb + 26)
                c.drawString(x + 6, yb + 8, cell)
        c.showPage()
        c.save()

        res = self.router.route_document(buf.getvalue(), "tables_booktabs_grid.pdf", "application/pdf")
        self.assertEqual(res.page_stats[0]["backend"], "pypdfium2")
        self.assertEqual(res.page_stats[0]["tables"], 2)
        self.assertTrue(
            any("Cache latency delta" in ln and "-12.5 (0.042)" in ln and "-18.3 (0.011)" in ln for ln in res.markdown.splitlines() if ln.startswith("|")),
            f"Booktabs signed row missing:\n{res.markdown}",
        )
        self.assertTrue(
            any("双栏论文" in ln and "pipeline_ocr" in ln and "2.15s" in ln for ln in res.markdown.splitlines() if ln.startswith("|")),
            f"Gridded CJK row missing:\n{res.markdown}",
        )

        # P1-1 regression: PDFium UTF-16 surrogate pairs (e.g. mathematical italic rho U+1D70C -> <D835DF0C>)
        # MUST decode to valid UTF-8 JSON without UnicodeEncodeError (surrogates not allowed)!
        cmap = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            b"/CMapName /TestUCS def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n"
            b"1 beginbfchar <40> <D835DF0C> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end\n"
        )
        content_stream = (
            b"BT /F1 11 Tf 48 760 Td "
            b"(Synthetic metric @ equals -1.234 across benchmark batches and scales cleanly with full UTF-16 surrogate pair decoding.) Tj ET\n"
        )
        objs = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >> endobj\n",
            b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 5 0 R >> endobj\n",
            f"5 0 obj << /Length {len(cmap)} >> stream\n".encode("ascii") + cmap + b"\nendstream endobj\n",
            f"6 0 obj << /Length {len(content_stream)} >> stream\n".encode("ascii") + content_stream + b"\nendstream endobj\n",
        ]
        pdf_io = io.BytesIO()
        pdf_io.write(b"%PDF-1.4\n")
        offsets = [0]
        for ob in objs:
            offsets.append(pdf_io.tell())
            pdf_io.write(ob)
        xref_pos = pdf_io.tell()
        pdf_io.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            pdf_io.write(f"{off:010d} 00000 n \n".encode("ascii"))
        pdf_io.write(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))

        res_sur = self.router.route_document(pdf_io.getvalue(), "math_surrogate.pdf", "application/pdf")
        encoded_json = json.dumps({"markdown": res_sur.markdown}, ensure_ascii=False).encode("utf-8")
        self.assertGreater(len(encoded_json), 50)
        self.assertIn("\U0001d70c", res_sur.markdown)

        # P1-2 regression: 2-column academic journal page WITH header & footer separator lines
        # MUST NOT be misclassified as a 2-column booktabs table AND MUST preserve strict 2-column reading order!
        buf2 = io.BytesIO()
        c2 = rl_canvas.Canvas(buf2, pagesize=(595, 842))
        c2.setLineWidth(1.0)
        c2.line(48, 842 - 72, 547, 842 - 72)   # Header rule
        c2.line(48, 842 - 750, 547, 842 - 750)  # Footer rule
        c2.setFont("Helvetica", 9.5)
        for li in range(18):
            y = 110 + li * 22
            c2.drawString(48, 842 - y, f"LEFT_COL_SENTENCE_{li:02d} discusses local calibration.")
            c2.drawString(315, 842 - y, f"RIGHT_COL_SENTENCE_{li:02d} verifies spatial invariance.")
        c2.showPage()
        c2.save()
        res_2c = self.router.route_document(buf2.getvalue(), "two_col_journal_hdr_ftr.pdf", "application/pdf")
        self.assertEqual(res_2c.page_stats[0]["tables"], 0, f"2-col journal misclassified as table:\n{res_2c.markdown}")
        pos_l17 = res_2c.markdown.find("LEFT_COL_SENTENCE_17")
        pos_r00 = res_2c.markdown.find("RIGHT_COL_SENTENCE_00")
        self.assertGreater(pos_l17, -1)
        self.assertGreater(pos_r00, pos_l17, "2-column reading order broken by header/footer lines!")

        # P1-2 regression #2: 2-column page WITH header/footer rules AND a genuine 3-line booktabs table in middle
        # MUST strip detached header/footer rules and extract ONLY the genuine inner table (zero dropped overhanging words!)
        buf3 = io.BytesIO()
        c3 = rl_canvas.Canvas(buf3, pagesize=(595, 842))
        c3.setLineWidth(0.8)
        c3.line(48, 842 - 65, 547, 842 - 65)    # Detached header rule
        c3.line(48, 842 - 775, 547, 842 - 775)  # Detached footer rule
        c3.setFont("Helvetica", 9.5)
        c3.drawString(48, 842 - 95, "Introductory prose paragraph before inner booktabs table " + ("text " * 12))
        # Inner 3-line booktabs table at y=240, 264, 330
        c3.line(70, 842 - 240, 520, 842 - 240)
        c3.line(70, 842 - 264, 520, 842 - 264)
        c3.line(70, 842 - 330, 520, 842 - 330)
        c3.drawString(74, 842 - 256, "Item")
        c3.drawString(260, 842 - 256, "Score")
        c3.drawString(400, 842 - 256, "Status")
        # Overhanging label starting slightly left of rule (x=62 < tx0=66) while its center is inside [tx0, tx1]!
        c3.drawString(62, 842 - 286, "OVERHANG_METRIC_ALPHA")
        c3.drawString(260, 842 - 286, "0.991")
        c3.drawString(400, 842 - 286, "PASS")
        c3.drawString(74, 842 - 314, "METRIC_BETA")
        c3.drawString(260, 842 - 314, "0.985")
        c3.drawString(400, 842 - 314, "PASS")
        c3.drawString(48, 842 - 420, "Concluding prose paragraph well below the inner booktabs table " + ("note " * 12))
        c3.showPage()
        c3.save()
        res_3t = self.router.route_document(buf3.getvalue(), "inner_table_with_hdr_ftr.pdf", "application/pdf")
        self.assertEqual(res_3t.page_stats[0]["tables"], 1)
        self.assertIn("OVERHANG_METRIC_ALPHA", res_3t.markdown)
        self.assertIn("Introductory prose paragraph", res_3t.markdown)
        self.assertIn("Concluding prose paragraph", res_3t.markdown)

    def test_15_audit_fixes_intent_cache_key_cls_idle_unload_and_booktabs_cfg(self):
        # 1. R5: word-boundary + negation guard in infer_prompt_intent (no false OCR trigger!)
        for non_ocr in (
            "Discuss democracy and mediocre microcracks in steel",
            "don't OCR this page, just describe the layout",
            "do not ocr this image",
            "不要OCR，直接看原图",
            "不用 ocr 识别",
        ):
            self.assertIsNone(infer_prompt_intent(non_ocr), f"False intent trigger on: {non_ocr!r}")
        for yes_pipe in ("please OCR this scan", "请做 OCR 提取", "把这份图转markdown", "请逐字提取内容"):
            self.assertEqual(infer_prompt_intent(yes_pipe), "pipeline", f"Missed pipeline intent: {yes_pipe!r}")
        self.assertEqual(infer_prompt_intent("UI review this screenshot"), "direct")
        self.assertIsNone(infer_prompt_intent("don't do UI review, just read the numbers"))

        # 2. F1/R4: MANIFEST.json has 7 selectable models (zero dead layoutv2), exact total_bytes
        manifest = json.loads((SVC_DIR / "MANIFEST.json").read_text(encoding="utf-8"))
        models = manifest["models"]
        self.assertEqual(len(models), 7)
        self.assertNotIn("layout/pp_doc_layoutv2.onnx", models)
        self.assertEqual(manifest["total_bytes"], sum(int(v["size"]) for v in models.values()))

        # 3. F1/R1: missing cls ONNX does NOT block startup when ocr_use_cls=False, DOES block when True
        with tempfile.TemporaryDirectory(prefix="x99_no_cls_") as td:
            td_p = Path(td)
            manifest_models = {}
            for rel in (
                "layout/pp_doc_layoutv3.onnx",
                "table/slanet-plus.onnx",
                "ocr/ppocrv5_det_mobile.onnx",
                "ocr/ppocrv5_rec_mobile.onnx",
            ):
                p = td_p / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                raw = (rel.encode("utf-8") * 128)[:2048]
                p.write_bytes(raw)
                manifest_models[rel] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            (td_p / "MANIFEST.json").write_text(json.dumps({"models": manifest_models}), encoding="utf-8")

            pool_no_cls = OfflineEnginePool(DocRouterConfig(model_root=str(td_p), ocr_use_cls=False, verify_manifest_sha256=True))
            self.assertTrue(pool_no_cls.manifest_verified)
            self.assertIsNone(pool_no_cls._cls_path)
            with self.assertRaises(FileNotFoundError):
                OfflineEnginePool(DocRouterConfig(model_root=str(td_p), ocr_use_cls=True, verify_manifest_sha256=True))

        # Verify real offline RapidOCR in self.pool initializes cleanly with text_cls=None when ocr_use_cls=False
        self.assertFalse(self.cfg.ocr_use_cls)
        self.assertIsNone(self.pool._cls_path)
        self.assertIsNone(getattr(self.pool._get_ocr(), "text_cls", None))

        # 4. F2/R2: cache_key isolates ocr_version and ocr_use_cls changes (zero stale cache collision)
        cfg_ck = DocRouterConfig(model_root=self.cfg.model_root, verify_manifest_sha256=False, ocr_version="ppocrv5", ocr_use_cls=False)
        r_ck = DocRouter(cfg_ck, _StubPool())  # type: ignore[arg-type]
        raw_doc = b"same payload bytes for cache key isolation"
        res_v5 = r_ck.route_document(raw_doc, "sample.txt", "text/plain")
        self.assertFalse(res_v5.cache_hit)
        res_v5_hit = r_ck.route_document(raw_doc, "sample.txt", "text/plain")
        self.assertTrue(res_v5_hit.cache_hit)
        cfg_ck.ocr_version = "ppocrv6"
        res_v6 = r_ck.route_document(raw_doc, "sample.txt", "text/plain")
        self.assertFalse(res_v6.cache_hit, "Switching ocr_version collided with ppocrv5 cache_key!")
        cfg_ck.ocr_use_cls = True
        res_cls = r_ck.route_document(raw_doc, "sample.txt", "text/plain")
        self.assertFalse(res_cls.cache_hit, "Switching ocr_use_cls collided with cls0 cache_key!")

        # 5. R3: idle engine unload in _idle_unload_loop MUST preserve parsed document result cache!
        class _UnloadTruePool(_StubPool):
            def maybe_unload_idle(self) -> bool:
                self.unloaded_calls += 1
                return True

        async def _check_idle():
            upool = _UnloadTruePool()
            urouter = DocRouter(cfg_ck, upool)  # type: ignore[arg-type]
            urouter.route_document(b"cached across engine unload", "keep.txt", "text/plain")
            self.assertEqual(urouter.get_stats()["result_cache_entries"], 1)
            stop_ev = asyncio.Event()
            task = asyncio.create_task(_idle_unload_loop(stop_ev, upool, urouter, interval_s=0.02))  # type: ignore[arg-type]
            await asyncio.sleep(0.08)
            stop_ev.set()
            await task
            self.assertGreaterEqual(upool.unloaded_calls, 1)
            self.assertEqual(urouter.get_stats()["result_cache_entries"], 1, "Idle engine unload wiped result cache!")

        asyncio.run(_check_idle())

        # 6. F4: booktabs thresholds are configurable via RouterThresholds without editing code
        buf_tall = io.BytesIO()
        ct = rl_canvas.Canvas(buf_tall, pagesize=(595, 842))
        ct.setFont("Helvetica", 9.5)
        ct.drawString(48, 842 - 40, "Tall 2-rule table configurability check " + ("ok " * 18))
        # 2-rule table spanning y=160..640 (~57% of page height: > default 0.50, < custom 0.70)
        ct.line(70, 842 - 160, 520, 842 - 160)
        ct.line(70, 842 - 640, 520, 842 - 640)
        for ri in range(6):
            yy = 200 + ri * 70
            ct.drawString(80, 842 - yy, f"Metric_{ri}")
            ct.drawString(300, 842 - yy, f"{10.5 + ri:.1f}")
        ct.showPage()
        ct.save()
        tall_bytes = buf_tall.getvalue()
        res_def = self.router.route_document(tall_bytes, "tall_2rule.pdf", "application/pdf")
        self.assertEqual(res_def.page_stats[0]["tables"], 0)
        cfg_tall = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(booktabs_2rule_max_height_ratio=0.70),
        )
        r_tall = DocRouter(cfg_tall, _StubPool())  # type: ignore[arg-type]
        res_tall = r_tall.route_document(tall_bytes, "tall_2rule.pdf", "application/pdf")
        self.assertEqual(res_tall.page_stats[0]["tables"], 1)

    def test_16_pdfium_thread_serialization_and_pdf_truncation_warnings_to_llm(self):
        # --- Part A: PDFium C-API must serialize across 4 threads while OCR/routing runs concurrently ---
        def _make_worker_pdf(idx: int) -> bytes:
            im = np.full((220, 280, 3), (30 + idx * 45, 90, 210 - idx * 30), dtype=np.uint8)
            _, png = cv2.imencode(".png", im)
            buf = io.BytesIO()
            c = rl_canvas.Canvas(buf, pagesize=(595, 842))
            c.setFont("Helvetica", 10)
            c.drawString(48, 842 - 50, f"WORKER_{idx}_HEADER " + ("content " * 18))
            c.line(60, 842 - 110, 500, 842 - 110)
            c.line(60, 842 - 134, 500, 842 - 134)
            c.line(60, 842 - 190, 500, 842 - 190)
            c.drawString(70, 842 - 126, "Key")
            c.drawString(300, 842 - 126, "Value")
            c.drawString(70, 842 - 156, f"Row_{idx}_A")
            c.drawString(300, 842 - 156, f"{100 + idx}.5")
            c.drawString(70, 842 - 180, f"Row_{idx}_B")
            c.drawString(300, 842 - 180, f"{200 + idx}.5")
            c.drawImage(ImageReader(io.BytesIO(png.tobytes())), 60, 842 - 440, width=220, height=160)
            c.showPage()
            c.save()
            return buf.getvalue()

        worker_pdfs = [_make_worker_pdf(i) for i in range(4)]

        # 1. Instrumented 4-thread race proof across BOTH pypdfium2 and pdfplumber:
        #    tracks PdfDocument + PdfPage + PdfBitmap handles (max_active <= 1, open == close)
        #    AND proves route_image barrier(4) runs concurrently outside _PDFIUM_LOCK!
        def _run_concurrent_handle_proof(backend_name: str) -> None:
            state_lock = threading.Lock()
            counts = {
                "doc_act": 0, "doc_max": 0, "doc_open": 0, "doc_close": 0,
                "pg_act": 0, "pg_max": 0, "pg_open": 0, "pg_close": 0,
                "bm_act": 0, "bm_max": 0, "bm_open": 0, "bm_close": 0,
            }
            orig_pdf_doc = native_parsers.pdfium.PdfDocument

            class _TrackedBitmap:
                def __init__(self, inner):
                    self._inner = inner
                    self._closed = False
                    with state_lock:
                        counts["bm_act"] += 1
                        counts["bm_open"] += 1
                        counts["bm_max"] = max(counts["bm_max"], counts["bm_act"])

                def to_pil(self):
                    return self._inner.to_pil()

                def close(self):
                    if not self._closed:
                        self._closed = True
                        try:
                            self._inner.close()
                        finally:
                            with state_lock:
                                counts["bm_act"] -= 1
                                counts["bm_close"] += 1

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            class _TrackedObj:
                def __init__(self, inner):
                    self._inner = inner

                def get_bitmap(self, *a, **kw):
                    return _TrackedBitmap(self._inner.get_bitmap(*a, **kw))

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            class _TrackedPage:
                def __init__(self, inner):
                    self._inner = inner
                    self._closed = False
                    with state_lock:
                        counts["pg_act"] += 1
                        counts["pg_open"] += 1
                        counts["pg_max"] = max(counts["pg_max"], counts["pg_act"])

                def get_objects(self, *a, **kw):
                    for o in self._inner.get_objects(*a, **kw):
                        yield _TrackedObj(o)

                def render(self, *a, **kw):
                    return _TrackedBitmap(self._inner.render(*a, **kw))

                def close(self):
                    if not self._closed:
                        self._closed = True
                        try:
                            self._inner.close()
                        finally:
                            with state_lock:
                                counts["pg_act"] -= 1
                                counts["pg_close"] += 1

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            class _TrackedPdfDoc:
                def __init__(self, *args, **kwargs):
                    with state_lock:
                        counts["doc_act"] += 1
                        counts["doc_open"] += 1
                        counts["doc_max"] = max(counts["doc_max"], counts["doc_act"])
                    time.sleep(0.015)
                    self._inner = orig_pdf_doc(*args, **kwargs)
                    self._closed = False

                def __len__(self):
                    return len(self._inner)

                def __getitem__(self, item):
                    return _TrackedPage(self._inner[item])

                def close(self):
                    if not self._closed:
                        self._closed = True
                        try:
                            self._inner.close()
                        finally:
                            with state_lock:
                                counts["doc_act"] -= 1
                                counts["doc_close"] += 1

            ocr_barrier = threading.Barrier(4, timeout=8.0)
            lock_state_in_ocr: list[bool] = []
            active_doc_in_ocr: list[int] = []

            class _BarrierRouter(DocRouter):
                def route_image(self, img_item, mode="auto", prompt_text="", batch_size=1, dry_run=False):
                    # All 4 threads must reach route_image simultaneously; impossible if _PDFIUM_LOCK were held here!
                    ocr_barrier.wait()
                    lock_state_in_ocr.append(native_parsers._PDFIUM_LOCK.locked())
                    with state_lock:
                        active_doc_in_ocr.append(counts["doc_act"])
                    return super().route_image(img_item, mode="direct", prompt_text=prompt_text, batch_size=batch_size, dry_run=dry_run)

            cfg_conc = DocRouterConfig(
                model_root=self.cfg.model_root,
                verify_manifest_sha256=False,
                pdf_backend=backend_name,
            )
            r_conc = _BarrierRouter(cfg_conc, _StubPool())  # type: ignore[arg-type]

            native_parsers.pdfium.PdfDocument = _TrackedPdfDoc  # type: ignore[misc]
            try:
                with ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [
                        ex.submit(r_conc.route_document, worker_pdfs[i], f"worker_{backend_name}_{i}.pdf", "application/pdf")
                        for i in range(4)
                    ]
                    results = [f.result(timeout=20.0) for f in futs]
            finally:
                native_parsers.pdfium.PdfDocument = orig_pdf_doc  # type: ignore[misc]

            self.assertEqual(counts["doc_open"], 4, f"{backend_name}: {counts}")
            self.assertEqual(counts["doc_close"], 4, f"{backend_name}: {counts}")
            self.assertEqual(counts["doc_act"], 0, f"{backend_name}: {counts}")
            self.assertEqual(counts["doc_max"], 1, f"{backend_name}: PdfDocument entered concurrently ({counts})!")
            self.assertEqual(counts["pg_open"], counts["pg_close"], f"{backend_name}: leaked PdfPage ({counts})")
            self.assertEqual(counts["pg_act"], 0)
            self.assertLessEqual(counts["pg_max"], 1, f"{backend_name}: PdfPage concurrent ({counts})")
            self.assertGreaterEqual(counts["bm_open"], 4)
            self.assertEqual(counts["bm_open"], counts["bm_close"], f"{backend_name}: leaked PdfBitmap ({counts})")
            self.assertEqual(counts["bm_act"], 0)
            self.assertLessEqual(counts["bm_max"], 1, f"{backend_name}: PdfBitmap concurrent ({counts})")
            self.assertEqual(lock_state_in_ocr, [False, False, False, False], "_PDFIUM_LOCK leaked into OCR/routing!")
            self.assertEqual(active_doc_in_ocr, [0, 0, 0, 0])
            for i, r in enumerate(results):
                self.assertIn(f"WORKER_{i}_HEADER", r.markdown)
                self.assertIn(f"Row_{i}_A", r.markdown)
                self.assertEqual(r.page_stats[0]["embedded_images"], 1)
                if backend_name == "pypdfium2":
                    self.assertEqual(r.page_stats[0]["tables"], 1)

        _run_concurrent_handle_proof("pypdfium2")
        try:
            import pdfplumber  # noqa: F401
            _has_pdfplumber = True
        except ImportError:
            _has_pdfplumber = False
        if _has_pdfplumber:
            _run_concurrent_handle_proof("pdfplumber")

        # 1b. Chunked FIFO fairness proof: 3x 1-page PDFs MUST finish BEFORE a concurrent 120-page PDF!
        long_buf = io.BytesIO()
        cl = rl_canvas.Canvas(long_buf, pagesize=(595, 842))
        cl.setFont("Helvetica", 10)
        for lp in range(1, 121):
            cl.drawString(48, 842 - 60, f"LONG_JOB_PAGE_{lp:03d} " + ("body " * 18))
            cl.showPage()
        cl.save()
        long_pdf_bytes = long_buf.getvalue()

        orig_pdf_doc2 = native_parsers.pdfium.PdfDocument
        long_started = threading.Event()

        class _FairPacePdfDoc:
            def __init__(self, raw_data, *args, **kwargs):
                self._inner = orig_pdf_doc2(raw_data, *args, **kwargs)
                if len(self._inner) >= 100:
                    long_started.set()
                    time.sleep(0.02)

            def __len__(self):
                return len(self._inner)

            def __getitem__(self, item):
                return self._inner[item]

            def close(self):
                self._inner.close()

        cfg_fair = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_lock_chunk_pages=8),
        )
        r_fair = DocRouter(cfg_fair, _StubPool())  # type: ignore[arg-type]
        finish_order: list[str] = []
        finish_lock = threading.Lock()

        def _run_fair_job(tag: str, raw: bytes, wait_long: bool):
            if wait_long:
                self.assertTrue(long_started.wait(timeout=5.0), "Long job never acquired PDFium lock")
            res_f = r_fair.route_document(raw, f"{tag}.pdf", "application/pdf", mode="direct")
            with finish_lock:
                finish_order.append(tag)
            return res_f

        native_parsers.pdfium.PdfDocument = _FairPacePdfDoc  # type: ignore[misc]
        try:
            with ThreadPoolExecutor(max_workers=4) as ex:
                flong = ex.submit(_run_fair_job, "long_120p", long_pdf_bytes, False)
                fshorts = [ex.submit(_run_fair_job, f"short_{i}", worker_pdfs[i], True) for i in range(3)]
                res_long = flong.result(timeout=20.0)
                res_shorts = [fs.result(timeout=20.0) for fs in fshorts]
        finally:
            native_parsers.pdfium.PdfDocument = orig_pdf_doc2  # type: ignore[misc]

        self.assertEqual(len(res_long.page_stats), 120)
        self.assertEqual(len(res_shorts), 3)
        self.assertEqual(finish_order[-1], "long_120p", f"Long PDF starved short PDFs! finish_order={finish_order}")

        # 2. Real unmocked 4-thread stress check directly on self.router (digital + scanned PDFs)
        scan_img = np.full((300, 400, 3), 240, dtype=np.uint8)
        cv2.rectangle(scan_img, (20, 20), (380, 280), (40, 40, 180), 3)
        _, scan_png = cv2.imencode(".png", scan_img)
        scan_pdf_buf = io.BytesIO()
        cs = rl_canvas.Canvas(scan_pdf_buf, pagesize=(595, 842))
        cs.drawImage(ImageReader(io.BytesIO(scan_png.tobytes())), 0, 0, width=595, height=842)
        cs.showPage()
        cs.save()
        stress_inputs = [
            (worker_pdfs[0], "real_c0.pdf"),
            (worker_pdfs[1], "real_c1.pdf"),
            (worker_pdfs[2], "real_c2.pdf"),
            (scan_pdf_buf.getvalue(), "real_scan3.pdf"),
        ]
        with ThreadPoolExecutor(max_workers=4) as ex:
            rfuts = [
                ex.submit(self.router.route_document, data, fn, "application/pdf", "direct")
                for data, fn in stress_inputs
            ]
            r_out = [f.result(timeout=20.0) for f in rfuts]
        for i in range(3):
            self.assertIn(f"WORKER_{i}_HEADER", r_out[i].markdown)
        self.assertEqual(r_out[3].page_stats[0]["route"], "rendered_scan_page")

        # --- Part B: PDF page-limit truncation warnings MUST be forwarded explicitly to the LLM ---
        def _make_n_page_digital_pdf(n_pages: int) -> bytes:
            buf = io.BytesIO()
            c = rl_canvas.Canvas(buf, pagesize=(595, 842))
            c.setFont("Helvetica", 11)
            for pi in range(1, n_pages + 1):
                c.drawString(48, 842 - 60, f"PAGE_{pi}_UNIQUE_MARKER " + ("paragraph " * 18))
                c.drawString(48, 842 - 84, f"Body details for digital page {pi} " + ("text " * 18))
                c.showPage()
            c.save()
            return buf.getvalue()

        def _make_n_page_scan_pdf(n_pages: int) -> bytes:
            buf = io.BytesIO()
            c = rl_canvas.Canvas(buf, pagesize=(595, 842))
            for pi in range(1, n_pages + 1):
                im = np.full((300, 400, 3), (200, 210 - pi * 20, 230), dtype=np.uint8)
                _, png = cv2.imencode(".png", im)
                c.drawImage(ImageReader(io.BytesIO(png.tobytes())), 0, 0, width=595, height=842)
                c.showPage()
            c.save()
            return buf.getvalue()

        pdf_5p = _make_n_page_digital_pdf(5)
        pdf_3p = _make_n_page_digital_pdf(3)
        pdf_2p = _make_n_page_digital_pdf(2)
        scan_3p = _make_n_page_scan_pdf(3)

        cfg_lim = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_pages=2),
        )
        r_lim = DocRouter(cfg_lim, _StubPool())  # type: ignore[arg-type]

        b64_5p = base64.b64encode(pdf_5p).decode("ascii")
        b64_3p = base64.b64encode(pdf_3p).decode("ascii")
        b64_2p = base64.b64encode(pdf_2p).decode("ascii")
        b64_scan3 = base64.b64encode(scan_3p).decode("ascii")

        # 1. OpenAI /v1/chat/completions (5-page PDF capped at 2 -> missing 3 pages: 3-5)
        oai_5p = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "file", "file": {"filename": "five_pages.pdf", "file_data": f"data:application/pdf;base64,{b64_5p}"}},
                    {"type": "text", "text": "Summarize the whole document."},
                ],
            }],
        }
        rew_oai, hdr_oai = rewrite_inference_payload(oai_5p, "/v1/chat/completions", None, r_lim, cfg_lim)
        oai_texts = "\n".join(p.get("text", "") for p in rew_oai["messages"][0]["content"] if p.get("type") == "text")
        self.assertEqual(hdr_oai.get("X-Doc-Router-Warnings"), "1")
        self.assertIn("文档解析截断/提示（five_pages.pdf）", oai_texts)
        self.assertIn("共 5 页", oai_texts)
        self.assertIn("第 1–2 页", oai_texts)
        self.assertIn("缺失后 3 页", oai_texts)
        self.assertIn("第 3–5 页", oai_texts)
        self.assertIn("PAGE_1_UNIQUE_MARKER", oai_texts)
        self.assertIn("PAGE_2_UNIQUE_MARKER", oai_texts)
        self.assertNotIn("PAGE_3_UNIQUE_MARKER", oai_texts)

        # 1b. Second call hits DocRouter cache and STILL forwards the truncation warning!
        rew_oai_hit, hdr_oai_hit = rewrite_inference_payload(oai_5p, "/v1/chat/completions", None, r_lim, cfg_lim)
        oai_hit_texts = "\n".join(p.get("text", "") for p in rew_oai_hit["messages"][0]["content"] if p.get("type") == "text")
        self.assertEqual(hdr_oai_hit.get("X-Doc-Router-Warnings"), "1")
        self.assertIn("缺失后 3 页", oai_hit_texts)

        # 2. OpenAI /v1/responses (nested input[].content AND top-level input_file)
        resp_5p = {
            "model": "qwen4-35b-a3b-doc",
            "input": [{
                "role": "user",
                "content": [
                    {"type": "input_file", "filename": "resp_five.pdf", "file_data": f"data:application/pdf;base64,{b64_5p}"},
                    {"type": "input_text", "text": "Read everything."},
                ],
            }],
        }
        rew_resp, hdr_resp = rewrite_inference_payload(resp_5p, "/v1/responses", None, r_lim, cfg_lim)
        resp_texts = "\n".join(p.get("text", "") for p in rew_resp["input"][0]["content"] if p.get("type") == "input_text")
        self.assertEqual(hdr_resp.get("X-Doc-Router-Warnings"), "1")
        self.assertIn("缺失后 3 页", resp_texts)
        self.assertIn("第 3–5 页", resp_texts)

        resp_top = {
            "model": "qwen4-35b-a3b-doc",
            "input": [
                {"type": "input_file", "filename": "top_five.pdf", "file_data": f"data:application/pdf;base64,{b64_5p}"},
            ],
        }
        rew_top, hdr_top = rewrite_inference_payload(resp_top, "/v1/responses", None, r_lim, cfg_lim)
        top_texts = "\n".join(p.get("text", "") for p in rew_top["input"] if p.get("type") == "input_text")
        self.assertEqual(hdr_top.get("X-Doc-Router-Warnings"), "1")
        self.assertIn("缺失后 3 页", top_texts)

        # 3. Anthropic /v1/messages (3-page PDF capped at 2 -> singular "缺失后 1 页（第 3 页）未读入")
        ant_3p = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "document", "title": "three_pages.pdf", "source": {"type": "base64", "media_type": "application/pdf", "data": b64_3p}},
                    {"type": "text", "text": "Check page 3."},
                ],
            }],
        }
        rew_ant, hdr_ant = rewrite_inference_payload(ant_3p, "/v1/messages", None, r_lim, cfg_lim)
        ant_texts = "\n".join(p.get("text", "") for p in rew_ant["messages"][0]["content"] if p.get("type") == "text")
        self.assertEqual(hdr_ant.get("X-Doc-Router-Warnings"), "1")
        self.assertIn("缺失后 1 页（第 3 页）未读入", ant_texts)
        self.assertNotIn("第 3–3 页", ant_texts)

        # 4. Pure-scanned 3-page PDF (all pages direct_vlm, zero native text) STILL prepends truncation warning before images!
        oai_scan3 = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "file", "file": {"filename": "scan3.pdf", "file_data": f"data:application/pdf;base64,{b64_scan3}"}},
                ],
            }],
        }
        rew_scan, hdr_scan = rewrite_inference_payload(oai_scan3, "/v1/chat/completions", "direct", r_lim, cfg_lim)
        scan_parts = rew_scan["messages"][0]["content"]
        self.assertEqual(hdr_scan.get("X-Doc-Router-Warnings"), "1")
        self.assertEqual(scan_parts[0]["type"], "text")
        self.assertIn("缺失后 1 页（第 3 页）未读入", scan_parts[0]["text"])
        self.assertEqual(sum(1 for p in scan_parts if p.get("type") == "image_url"), 2)

        # 5. Non-truncated 2-page PDF (within limit=2) produces zero warnings and no truncation banner
        oai_2p = {
            "model": "qwen4-35b-a3b-doc",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "file", "file": {"filename": "two_pages.pdf", "file_data": f"data:application/pdf;base64,{b64_2p}"}},
                ],
            }],
        }
        rew_2p, hdr_2p = rewrite_inference_payload(oai_2p, "/v1/chat/completions", None, r_lim, cfg_lim)
        p2_texts = "\n".join(p.get("text", "") for p in rew_2p["messages"][0]["content"] if p.get("type") == "text")
        self.assertEqual(hdr_2p.get("X-Doc-Router-Warnings"), "0")
        self.assertNotIn("文档解析截断/提示", p2_texts)

        # 6. Full ASGI create_app() E2E: non-stream + SSE stream=True + multi-attachment + cache-hit + zero duplicate warnings
        async def _run_asgi_warning_checks():
            seen_payloads: list[dict] = []

            def _mock_up(req: httpx.Request) -> httpx.Response:
                body_j = json.loads(req.content.decode("utf-8"))
                seen_payloads.append(body_j)
                if body_j.get("stream"):
                    sse_b = b"data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n"
                    return httpx.Response(200, content=sse_b, headers={"content-type": "text/event-stream"})
                return httpx.Response(200, json={"id": "ok", "choices": [{"message": {"content": "ok"}}]})

            app_w = create_app(
                cfg=cfg_lim,
                pool=_StubPool(),  # type: ignore[arg-type]
                router=r_lim,
                http_transport=httpx.MockTransport(_mock_up),
            )
            async with app_w.router.lifespan_context(app_w):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_w), base_url="http://127.0.0.1:8095") as c:
                    # /stats exposes effective_budgets; /v1/doc/parse & route-preview expose budget_summary
                    st_j = (await c.get("/stats")).json()
                    self.assertIn("effective_budgets", st_j)
                    self.assertEqual(st_j["effective_budgets"]["effective_max_pages"], 2)
                    p_j = (await c.post("/v1/doc/parse", files={"file": ("five.pdf", pdf_5p, "application/pdf")})).json()
                    self.assertIn("budget_summary", p_j)
                    self.assertEqual(len(p_j["warnings"]), 1)
                    pv_j = (await c.post("/v1/doc/route-preview", files={"file": ("five.pdf", pdf_5p, "application/pdf")})).json()
                    self.assertIn("budget_summary", pv_j)

                    # text_passthrough always emits X-Doc-Router-Warnings: 0
                    rt_pass = await c.post("/v1/chat/completions", json={"model": "qwen4-35b-a3b-doc", "messages": [{"role": "user", "content": "hi"}]})
                    self.assertEqual(rt_pass.status_code, 200)
                    self.assertEqual(rt_pass.headers.get("x-doc-router-warnings"), "0")

                    # Non-stream multi-attachment (2 truncated PDFs) -> X-Doc-Router-Warnings: 2 + zero duplicate warning prose
                    multi_req = {
                        "model": "qwen4-35b-a3b-doc",
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "file", "file": {"filename": "doc_a.pdf", "file_data": f"data:application/pdf;base64,{b64_5p}"}},
                                {"type": "file", "file": {"filename": "doc_b.pdf", "file_data": f"data:application/pdf;base64,{b64_3p}"}},
                                {"type": "text", "text": "Compare doc_a and doc_b"},
                            ],
                        }],
                    }
                    r_multi = await c.post("/v1/chat/completions", json=multi_req)
                    self.assertEqual(r_multi.status_code, 200)
                    self.assertEqual(r_multi.headers.get("x-doc-router-warnings"), "2")
                    fwd_parts = seen_payloads[-1]["messages"][0]["content"]
                    fwd_text = "\n".join(p.get("text", "") for p in fwd_parts if p.get("type") == "text")
                    self.assertEqual(fwd_text.count("缺失后 3 页"), 1, "Duplicate full warning prose for doc_a!")
                    self.assertEqual(fwd_text.count("缺失后 1 页"), 1, "Duplicate full warning prose for doc_b!")
                    self.assertIn("已读入部分", fwd_text)

                    # Cache-hit SSE stream=True preserves X-Doc-Router-Warnings: 2
                    multi_sse = dict(multi_req, stream=True)
                    r_sse = await c.post("/v1/chat/completions", json=multi_sse)
                    self.assertEqual(r_sse.status_code, 200)
                    self.assertEqual(r_sse.headers.get("x-doc-router-warnings"), "2")
                    self.assertIn("[DONE]", r_sse.text)

        asyncio.run(_run_asgi_warning_checks())

    def test_17_budget_sparse_500p_blank_vector_and_ppt_template_vs_dual_layer(self):
        # (a) 500-page sparse digital PDF (15-25 chars/page) -> 0 scan renders, p1 & p500 intact, < 5s
        buf_500 = io.BytesIO()
        c = rl_canvas.Canvas(buf_500, pagesize=(595, 842))
        c.setFont("Helvetica", 11)
        for p in range(1, 501):
            c.drawString(60, 760, f"Slide {p:03d}: KPI +{p % 17}%")
            c.showPage()
        c.save()
        pdf_500 = buf_500.getvalue()

        cfg_def = DocRouterConfig(model_root=self.cfg.model_root, verify_manifest_sha256=False)
        r_def = DocRouter(cfg_def, _StubPool())  # type: ignore[arg-type]
        t0 = time.perf_counter()
        res_500 = r_def.route_document(pdf_500, "sparse_500.pdf", "application/pdf")
        dt_500 = time.perf_counter() - t0
        self.assertEqual(len(res_500.page_stats), 500)
        self.assertEqual(sum(1 for ps in res_500.page_stats if ps["route"] == "rendered_scan_page"), 0)
        self.assertIn("Slide 001: KPI", res_500.markdown)
        self.assertIn("Slide 500: KPI", res_500.markdown)
        self.assertEqual(res_500.warnings, [])
        self.assertLess(dt_500, 5.0, f"500p sparse digital PDF took too long: {dt_500:.2f}s")

        # (b) Blank pages: p2 blank -> blank_page with 0 scan renders; all-blank PDF emits explicit warning
        buf_blk = io.BytesIO()
        cb = rl_canvas.Canvas(buf_blk, pagesize=(595, 842))
        cb.setFont("Helvetica", 11)
        cb.drawString(48, 760, "PAGE_ONE_DIGITAL_CONTENT " + ("alpha " * 20))
        cb.showPage()
        cb.showPage()  # truly blank p2
        cb.drawString(48, 760, "PAGE_THREE_DIGITAL_CONTENT " + ("omega " * 20))
        cb.showPage()
        cb.save()
        res_blk = r_def.route_document(buf_blk.getvalue(), "with_blank.pdf", "application/pdf")
        self.assertEqual([ps["route"] for ps in res_blk.page_stats], ["native_pdf", "blank_page", "native_pdf"])
        self.assertEqual(len(res_blk.images_for_vlm), 0)
        self.assertIn("PAGE_ONE_DIGITAL_CONTENT", res_blk.markdown)
        self.assertIn("PAGE_THREE_DIGITAL_CONTENT", res_blk.markdown)

        buf_all_blk = io.BytesIO()
        cab = rl_canvas.Canvas(buf_all_blk, pagesize=(595, 842))
        cab.showPage()
        cab.showPage()
        cab.save()
        res_all_blk = r_def.route_document(buf_all_blk.getvalue(), "all_blank.pdf", "application/pdf")
        self.assertEqual([ps["route"] for ps in res_all_blk.page_stats], ["blank_page", "blank_page"])
        self.assertTrue(any("空白页" in w for w in res_all_blk.warnings), res_all_blk.warnings)

        # (c) Vector-outline-font / vector-only page MUST render; non-table dense vector chart MUST crop selectively
        buf_vec = io.BytesIO()
        cv_c = rl_canvas.Canvas(buf_vec, pagesize=(595, 842))
        # Page 1: page number only ("1", text_chars<=5) + 60 multi-segment curves -> MUST NOT classify as sparse digital!
        cv_c.setFont("Helvetica", 9)
        cv_c.drawString(540, 30, "1")
        for k in range(60):
            p = cv_c.beginPath()
            x0 = 60 + (k % 12) * 38
            y0 = 740 - (k // 12) * 90
            p.moveTo(x0, y0)
            p.lineTo(x0 + 24, y0)
            p.lineTo(x0 + 24, y0 - 28)
            p.lineTo(x0, y0 - 28)
            p.lineTo(x0 + 12, y0 - 14)
            p.close()
            cv_c.drawPath(p, stroke=1, fill=0)
        cv_c.showPage()

        # Page 2: digital prose + dense non-table vector bar/line plot in y=300..560 -> native_pdf + >=1 vector_chart
        cv_c.setFont("Helvetica", 11)
        cv_c.drawString(48, 780, "VECTOR_CHART_BODY_PROSE " + ("analysis " * 18))
        cv_c.drawString(48, 760, "Observed metrics plotted in vector figure below " + ("details " * 16))
        for bi in range(36):
            p = cv_c.beginPath()
            bx = 80 + bi * 10.5
            bh = 30 + ((bi * 37) % 160)
            p.moveTo(bx, 300)
            p.lineTo(bx + 7, 300)
            p.lineTo(bx + 7, 300 + bh)
            p.lineTo(bx, 300 + bh)
            p.close()
            cv_c.drawPath(p, stroke=1, fill=1)
        cv_c.showPage()
        cv_c.save()

        res_vec = r_def.route_document(buf_vec.getvalue(), "vector_test.pdf", "application/pdf", mode="direct")
        self.assertEqual(res_vec.page_stats[0]["route"], "rendered_scan_page", f"Outlined-font page falsely dropped: {res_vec.page_stats[0]}")
        self.assertEqual(res_vec.page_stats[1]["route"], "native_pdf")
        self.assertGreaterEqual(res_vec.page_stats[1].get("vector_charts", 0), 1, f"Vector chart missed: {res_vec.page_stats[1]}")
        self.assertIn("VECTOR_CHART_BODY_PROSE", res_vec.markdown)
        self.assertTrue(any("p2_vec1" in im["id"] for im in res_vec.images_for_vlm), res_vec.images_for_vlm)

        # (d) PPT repeated full-page background + visible text -> native_pdf (bg deduped) vs dual-layer scan (3 Tr) -> rendered_scan_page
        bg_img = np.full((600, 800, 3), (235, 240, 248), dtype=np.uint8)
        cv2.rectangle(bg_img, (0, 0), (800, 60), (45, 70, 120), -1)
        _, bg_png = cv2.imencode(".png", bg_img)
        bg_bytes = bg_png.tobytes()

        buf_ppt = io.BytesIO()
        cp = rl_canvas.Canvas(buf_ppt, pagesize=(800, 600))
        cp.setFont("Helvetica", 12)
        for sp in range(1, 5):
            cp.drawImage(ImageReader(io.BytesIO(bg_bytes)), 0, 0, width=800, height=600)
            cp.drawString(50, 500, f"PPT_SLIDE_{sp}_TITLE " + ("roadmap " * 18))
            cp.drawString(50, 460, f"Slide {sp} bullet content describing deployment milestones " + ("item " * 14))
            cp.showPage()
        cp.save()
        res_ppt = r_def.route_document(buf_ppt.getvalue(), "ppt_bg.pdf", "application/pdf", mode="direct")
        self.assertEqual([ps["route"] for ps in res_ppt.page_stats], ["native_pdf"] * 4)
        self.assertTrue(all(ps.get("template_bg_filtered") for ps in res_ppt.page_stats))
        self.assertEqual(len(res_ppt.images_for_vlm), 0, "Repeated PPT template wallpaper leaked into VLM images!")
        self.assertIn("PPT_SLIDE_1_TITLE", res_ppt.markdown)
        self.assertIn("PPT_SLIDE_4_TITLE", res_ppt.markdown)

        # Dual-layer searchable scan (3 pages with identical scan backdrop + invisible `3 Tr` OCR layer):
        # MUST NOT trigger PPT template-bg exclusion — all 3 pages MUST rasterize!
        buf_dl = io.BytesIO()
        cdl = rl_canvas.Canvas(buf_dl, pagesize=(595, 842))
        for dp in range(1, 4):
            cdl.drawImage(ImageReader(io.BytesIO(bg_bytes)), 0, 0, width=595, height=842)
            cdl.saveState()
            cdl._code.append("3 Tr")
            cdl.setFont("Helvetica", 11)
            cdl.drawString(48, 760, f"INVISIBLE_OCR_LAYER_P{dp} " + ("hidden " * 25))
            cdl.restoreState()
            cdl.showPage()
        cdl.save()
        res_dl = r_def.route_document(buf_dl.getvalue(), "dual_layer_scan.pdf", "application/pdf", mode="direct")
        self.assertEqual([ps["route"] for ps in res_dl.page_stats], ["rendered_scan_page"] * 3, "Dual-layer invisible-OCR scan must render!")

    def test_18_char_budget_cjk_safe_and_scan_bomb_timeout_no_cache(self):
        # (e) Default pdf_max_text_chars is CJK-safe (< 155K QSA Top-K cliff with 16 VLM images)
        self.assertLessEqual(RouterThresholds().pdf_max_text_chars, 120_000)

        cjk_font = _ensure_cjk_cid_font()
        buf_cjk = io.BytesIO()
        cc = rl_canvas.Canvas(buf_cjk, pagesize=(595, 842))
        for pi in range(1, 11):
            cc.setFont(cjk_font, 10)
            cc.drawString(48, 842 - 48, f"第{pi}页中文密集正文测试标记")
            for li in range(14):
                cc.drawString(48, 842 - (74 + li * 20), f"第{pi}页第{li+1}行：双路显卡离线长上下文压测验证样本数据段落内容记录与分析。" * 2)
            # Add a 3-line booktabs table on every page to prove cutoff NEVER splits mid-table!
            cc.line(50, 842 - 380, 520, 842 - 380)
            cc.line(50, 842 - 404, 520, 842 - 404)
            cc.line(50, 842 - 460, 520, 842 - 460)
            cc.setFont("Helvetica", 9)
            cc.drawString(60, 842 - 396, "Metric")
            cc.drawString(300, 842 - 396, "Value")
            cc.drawString(60, 842 - 425, f"Page{pi}_Lat")
            cc.drawString(300, 842 - 425, f"{10 + pi}.5ms")
            cc.drawString(60, 842 - 448, f"Page{pi}_Tok")
            cc.drawString(300, 842 - 448, f"{400 + pi}")
            cc.showPage()
        cc.save()
        cjk_bytes = buf_cjk.getvalue()

        cfg_ch = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_text_chars=3500),
        )
        r_ch = DocRouter(cfg_ch, _StubPool())  # type: ignore[arg-type]
        res_ch = r_ch.route_document(cjk_bytes, "cjk_dense.pdf", "application/pdf")
        self.assertGreaterEqual(res_ch.budget_summary["pages_emitted"], 1)
        self.assertLess(res_ch.budget_summary["pages_emitted"], 10)
        self.assertEqual(res_ch.budget_summary["stopped_reason"], "pdf_max_text_chars")
        self.assertTrue(any("字符预算上限" in w and "未读入" in w for w in res_ch.warnings), res_ch.warnings)
        # Never cuts mid-Markdown-table row
        for ln in res_ch.markdown.splitlines():
            if ln.startswith("|"):
                self.assertTrue(ln.endswith("|"), f"Truncated mid-table row: {ln!r}")

        # Proxy forwards top warning banner + concise tail notice with zero duplicate warning prose
        b64_cjk = base64.b64encode(cjk_bytes).decode("ascii")
        rew_ch, hdr_ch = rewrite_inference_payload(
            {
                "model": "qwen4-35b-a3b-doc",
                "messages": [{
                    "role": "user",
                    "content": [{"type": "file", "file": {"filename": "cjk_dense.pdf", "file_data": f"data:application/pdf;base64,{b64_cjk}"}}],
                }],
            },
            "/v1/chat/completions",
            None,
            r_ch,
            cfg_ch,
        )
        self.assertEqual(hdr_ch["X-Doc-Router-Warnings"], "1")
        ch_parts = rew_ch["messages"][0]["content"]
        self.assertIn("字符预算上限", ch_parts[0]["text"])
        self.assertIn("已读入部分", ch_parts[-1]["text"])
        joined_ch = "\n".join(p.get("text", "") for p in ch_parts if p.get("type") == "text")
        self.assertEqual(joined_ch.count("字符预算上限"), 1)

        # (f1) Mixed scan bomb (5 scans + 2 digital tail pages) with pdf_max_render_pages=3 -> skips scans 4-5, keeps digital 6-7!
        scan_tile = np.full((300, 400, 3), (215, 225, 235), dtype=np.uint8)
        _, scan_tile_png = cv2.imencode(".png", scan_tile)
        buf_mix = io.BytesIO()
        cm = rl_canvas.Canvas(buf_mix, pagesize=(595, 842))
        for sp in range(1, 6):
            cm.drawImage(ImageReader(io.BytesIO(scan_tile_png.tobytes())), 0, 0, width=595, height=842)
            cm.showPage()
        cm.setFont("Helvetica", 11)
        for dp in (6, 7):
            cm.drawString(48, 760, f"TAIL_DIGITAL_PAGE_{dp} " + ("preserved " * 18))
            cm.showPage()
        cm.save()

        cfg_ren = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_render_pages=3),
        )
        r_ren = DocRouter(cfg_ren, _StubPool())  # type: ignore[arg-type]
        res_mix = r_ren.route_document(buf_mix.getvalue(), "mix_scan.pdf", "application/pdf", mode="direct")
        self.assertEqual(len(res_mix.images_for_vlm), 3)
        self.assertIn("TAIL_DIGITAL_PAGE_6", res_mix.markdown)
        self.assertIn("TAIL_DIGITAL_PAGE_7", res_mix.markdown)
        self.assertTrue(any("扫描页渲染上限" in w and "第 4–5 页" in w for w in res_mix.warnings), res_mix.warnings)

        # (f2) 50-page scan bomb with tight wall-clock deadline across parse + OCR -> graceful stop, NOT cached!
        buf_bomb = io.BytesIO()
        cbomb = rl_canvas.Canvas(buf_bomb, pagesize=(595, 842))
        for bp in range(50):
            cbomb.drawImage(ImageReader(io.BytesIO(scan_tile_png.tobytes())), 0, 0, width=595, height=842)
            cbomb.showPage()
        cbomb.save()
        bomb_bytes = buf_bomb.getvalue()

        class _SlowOcrPool(_StubPool):
            def run_layout(self, img_bgr, deadline=None):
                time.sleep(0.06)
                if deadline is not None and time.monotonic() >= deadline:
                    from engines import DocBudgetExceededError
                    raise DocBudgetExceededError("slow_layout")
                return [[40.0, 40.0, 1200.0, 1200.0]], ["text"], [0.95], 60.0

            def run_ocr(self, img_bgr, deadline=None):
                if deadline is not None and time.monotonic() >= deadline:
                    from engines import DocBudgetExceededError
                    raise DocBudgetExceededError("slow_ocr")
                return (
                    [np.array([[50, 50], [400, 50], [400, 90], [50, 90]], dtype=np.float32)],
                    ["SCANNED_BOMB_PAGE_OK " + ("text " * 10)],
                    [0.95],
                    10.0,
                )

        cfg_bomb = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_render_pages=6, pdf_max_parse_s=10.0, doc_max_wall_s=0.22),
        )
        r_bomb = DocRouter(cfg_bomb, _SlowOcrPool())  # type: ignore[arg-type]
        res_bomb = r_bomb.route_document(bomb_bytes, "scan_bomb_50p.pdf", "application/pdf", mode="pipeline")
        self.assertTrue(res_bomb.budget_summary["wall_timeout_hit"])
        self.assertIn("timeout", res_bomb.primary_route)
        res_bomb.primary_route.encode("ascii")
        self.assertTrue(any("未读入" in w for w in res_bomb.warnings), res_bomb.warnings)
        self.assertEqual(r_bomb.get_stats()["result_cache_entries"], 0, "Wall-clock timeout result poisoned cache!")

    def test_19_two_stream_visual_budget_splicing_and_academic_13p_non_regression(self):
        # (g) 25-visual PDF with pdf_max_vlm_images=6 -> exact 6 highest-priority in monotonic original order,
        #     19 atomic placeholders, 0 dangling anchors, reconciled markdown/images_for_vlm/warnings
        buf_25 = io.BytesIO()
        c = rl_canvas.Canvas(buf_25, pagesize=(595, 842))
        c.setFont("Helvetica", 10)
        img_counter = 0
        for p in range(1, 11):
            c.drawString(48, 800, f"VIS_PAGE_{p:02d}_INTRO " + ("section " * 18))
            n_on_page = 3 if p <= 5 else 2  # 5*3 + 5*2 = 25 unique images!
            for j in range(n_on_page):
                img_counter += 1
                is_banner = (p <= 3 and j == 0)  # 3 skinny wide banners -> penalized (ar > 4.5)!
                if is_banner:
                    arr = np.full((190, 960, 3), (40 + img_counter * 7, 120, 210 - img_counter * 5), dtype=np.uint8)
                    cv2.line(arr, (10, 95), (950, 95), (img_counter * 9 % 255, 20, 20), 6)
                    dw, dh = 460, 90
                else:
                    arr = np.full((320, 480, 3), (245, 245, 245), dtype=np.uint8)
                    cv2.rectangle(arr, (20, 20), (460, 300), (30 + img_counter * 8 % 200, 80, 180), 4)
                    cv2.line(arr, (40, 260), (440, 40 + (img_counter * 7) % 180), (200, 40, 40), 5)
                    dw, dh = 220, 150
                _, png = cv2.imencode(".png", arr)
                y_pos = 580 - j * 210
                c.drawImage(ImageReader(io.BytesIO(png.tobytes())), 60, y_pos, width=dw, height=dh)
            c.drawString(48, 40, f"VIS_PAGE_{p:02d}_FOOTER " + ("closing " * 18))
            c.showPage()
        c.save()
        pdf_25 = buf_25.getvalue()

        cfg_v6 = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_vlm_images=6),
        )
        r_v6 = DocRouter(cfg_v6, _StubPool())  # type: ignore[arg-type]
        res_v6 = r_v6.route_document(pdf_25, "visual25.pdf", "application/pdf", mode="direct")

        self.assertEqual(len(res_v6.images_for_vlm), 6)
        self.assertEqual(res_v6.budget_summary["vlm_images_kept"], 6)
        self.assertEqual(res_v6.budget_summary["vlm_images_omitted"], 19)
        ob_img_ids = [b["id"] for b in res_v6.ordered_blocks if b.get("type") == "image"]
        vlm_ids = [im["id"] for im in res_v6.images_for_vlm]
        self.assertEqual(ob_img_ids, vlm_ids)
        # Strict monotonic page order across kept visuals AND none of the 3 skinny banners beat normal charts!
        kept_pages = [int(im["id"].split("#p")[1].split("_")[0]) for im in res_v6.images_for_vlm]
        self.assertEqual(kept_pages, sorted(kept_pages))
        self.assertEqual(len(set(kept_pages)), 6, f"2-pass diversity should span 6 distinct pages: {kept_pages}")
        for banner_id in ("visual25.pdf#p1_img1", "visual25.pdf#p2_img1", "visual25.pdf#p3_img1"):
            self.assertNotIn(banner_id, vlm_ids, f"Skinny banner {banner_id} beat higher-value charts!")
            self.assertNotIn(f"原位插图 `{banner_id}`", res_v6.markdown, f"Dangling anchor for {banner_id}!")
            self.assertIn(f"省略次要插图 `{banner_id}`", res_v6.markdown)
        self.assertEqual(res_v6.markdown.count("省略次要插图"), 19)
        self.assertEqual(res_v6.markdown.count("原位插图"), 6)
        self.assertTrue(any("单文档视觉上限" in w and "保留 6 张" in w for w in res_v6.warnings), res_v6.warnings)

        # Hybrid PDF ordering proof: p1(digital) < p2(scanned OCR) < p3(digital) in BOTH ordered_blocks AND markdown!
        class _HybridPool(_StubPool):
            def run_layout(self, img_bgr, deadline=None):
                return [[40.0, 40.0, 1200.0, 1200.0]], ["text"], [0.95], 1.0

            def run_ocr(self, img_bgr, deadline=None):
                return (
                    [np.array([[60, 60], [500, 60], [500, 100], [60, 100]], dtype=np.float32)],
                    ["HYBRID_P2_SCANNED_OCR_UNIQUE_MARKER"],
                    [0.96],
                    1.0,
                )

        buf_hyb = io.BytesIO()
        ch = rl_canvas.Canvas(buf_hyb, pagesize=(595, 842))
        ch.setFont("Helvetica", 11)
        ch.drawString(48, 760, "HYBRID_P1_DIGITAL_MARKER " + ("alpha " * 20))
        ch.showPage()
        scan_p2 = np.full((300, 400, 3), (242, 242, 242), dtype=np.uint8)
        _, scan_p2_png = cv2.imencode(".png", scan_p2)
        ch.drawImage(ImageReader(io.BytesIO(scan_p2_png.tobytes())), 0, 0, width=595, height=842)
        ch.showPage()
        ch.drawString(48, 760, "HYBRID_P3_DIGITAL_MARKER " + ("gamma " * 20))
        ch.showPage()
        ch.save()

        r_hyb = DocRouter(cfg_v6, _HybridPool())  # type: ignore[arg-type]
        res_hyb = r_hyb.route_document(buf_hyb.getvalue(), "hybrid3.pdf", "application/pdf")
        p1_i = res_hyb.markdown.find("HYBRID_P1_DIGITAL_MARKER")
        p2_i = res_hyb.markdown.find("HYBRID_P2_SCANNED_OCR_UNIQUE_MARKER")
        p3_i = res_hyb.markdown.find("HYBRID_P3_DIGITAL_MARKER")
        self.assertTrue(0 <= p1_i < p2_i < p3_i, f"Hybrid markdown out of order: {(p1_i, p2_i, p3_i)}")

        # Office (DOCX) visual cap parity (4 images capped at 2)
        docx_buf = io.BytesIO()
        dd = DocxDocument()
        for di in range(4):
            dd.add_paragraph(f"DOCX_SECTION_{di}")
            arr = np.full((240, 320, 3), (30 + di * 50, 90, 200 - di * 40), dtype=np.uint8)
            _, png = cv2.imencode(".png", arr)
            dd.add_picture(io.BytesIO(png.tobytes()))
        dd.save(docx_buf)
        cfg_d2 = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            thresholds=RouterThresholds(pdf_max_vlm_images=2),
        )
        r_d2 = DocRouter(cfg_d2, _StubPool())  # type: ignore[arg-type]
        res_d2 = r_d2.route_document(docx_buf.getvalue(), "four_imgs.docx")
        self.assertEqual(len(res_d2.images_for_vlm), 2)
        self.assertEqual(res_d2.markdown.count("省略次要插图"), 2)

        # (h) 13-page academic PDF non-regression (p6 2 charts = 34.5% area, p7 1 chart = 30.7%, 3 booktabs tables)
        buf_acad = io.BytesIO()
        ce = rl_canvas.Canvas(buf_acad, pagesize=(595, 842))
        page_area = 595.0 * 842.0
        for ep in range(1, 14):
            ce.setFont("Helvetica", 10)
            ce.drawString(48, 800, f"ACAD_SYNTH_PAGE_{ep:02d} " + ("benchmark " * 18))
            ce.drawString(48, 780, "Evaluating spatial invariance and calibration stability " + ("metric " * 15))
            if ep in (3, 5, 9):
                ce.line(60, 700, 520, 700)
                ce.line(60, 676, 520, 676)
                ce.line(60, 610, 520, 610)
                ce.drawString(70, 684, "Factor")
                ce.drawString(280, 684, "Estimate")
                ce.drawString(420, 684, "Pval")
                ce.drawString(70, 654, f"Row_{ep}_A")
                ce.drawString(280, 654, "-0.42")
                ce.drawString(420, 654, "0.003")
                ce.drawString(70, 630, f"Row_{ep}_B")
                ce.drawString(280, 630, "+0.81")
                ce.drawString(420, 630, "0.011")
            if ep == 6:
                # Two charts totaling ~34.5% of page area (each ~17.25% -> 480x180 pt = 86,400 / 500,990 = 17.25%)
                for ci in range(2):
                    arr = np.full((300, 600, 3), (245, 240 - ci * 20, 235), dtype=np.uint8)
                    cv2.line(arr, (40, 250), (560, 40 + ci * 50), (200 - ci * 120, 60, 60 + ci * 120), 5)
                    _, png = cv2.imencode(".png", arr)
                    ce.drawImage(ImageReader(io.BytesIO(png.tobytes())), 58, 520 - ci * 240, width=480, height=180)
            if ep == 7:
                # One chart covering ~30.7% of page area (480x320 pt = 153,600 / 500,990 = 30.66%)
                arr = np.full((400, 600, 3), (240, 248, 240), dtype=np.uint8)
                cv2.rectangle(arr, (40, 40), (560, 360), (40, 140, 70), 4)
                _, png = cv2.imencode(".png", arr)
                ce.drawImage(ImageReader(io.BytesIO(png.tobytes())), 58, 360, width=480, height=320)
            ce.showPage()
        ce.save()

        cfg_acad = DocRouterConfig(model_root=self.cfg.model_root, verify_manifest_sha256=False)
        r_acad = DocRouter(cfg_acad, _StubPool())  # type: ignore[arg-type]
        res_acad = r_acad.route_document(buf_acad.getvalue(), "academic_synth_13p.pdf", "application/pdf", mode="direct")
        self.assertEqual(len(res_acad.page_stats), 13)
        self.assertEqual(res_acad.page_stats[5]["route"], "native_pdf")
        self.assertEqual(res_acad.page_stats[6]["route"], "native_pdf")
        self.assertGreater(res_acad.page_stats[5]["total_img_coverage"], 0.30)
        self.assertGreater(res_acad.page_stats[6]["total_img_coverage"], 0.28)
        self.assertEqual(len(res_acad.images_for_vlm), 3)
        self.assertEqual(sum(ps.get("tables", 0) for ps in res_acad.page_stats), 3)
        self.assertEqual(res_acad.warnings, [])
        self.assertEqual([b["type"] for b in res_acad.ordered_blocks], ["text", "image", "text", "image", "text", "image", "text"])

    def test_20_legacy_config_compat_cache_isolation_and_non_pdf_warnings(self):
        # (i) config.json.tmpl parity with RouterThresholds & legacy pdf_max_pages deprecation warning
        tmpl = json.loads((SVC_DIR / "config.json.tmpl").read_text(encoding="utf-8"))
        self.assertIsNone(tmpl["thresholds"]["pdf_max_pages"])
        self.assertEqual(set(tmpl["thresholds"].keys()), set(RouterThresholds().__dict__.keys()))

        with tempfile.TemporaryDirectory(prefix="x99_cfg_compat_") as td:
            legacy_p = Path(td) / "legacy_config.json"
            legacy_p.write_text(json.dumps({"thresholds": {"pdf_max_pages": 40}}), encoding="utf-8")
            with self.assertLogs("x99-doc-router", level="WARNING") as cm:
                cfg_leg = DocRouterConfig.load(legacy_p)
            self.assertTrue(any("pdf_max_pages=40" in m for m in cm.output))
            self.assertEqual(cfg_leg.thresholds.effective_pdf_page_limit(), (40, "pdf_max_pages"))

            modern_p = Path(td) / "modern_config.json"
            modern_p.write_text(json.dumps({"thresholds": {"pdf_max_pages": None}}), encoding="utf-8")
            cfg_mod = DocRouterConfig.load(modern_p)
            self.assertEqual(cfg_mod.thresholds.effective_pdf_page_limit(), (500, "pdf_hard_max_pages"))

        # cache_key budget isolation across pdf_max_pages / pdf_max_text_chars / pdf_max_vlm_images
        buf_3p = io.BytesIO()
        c3 = rl_canvas.Canvas(buf_3p, pagesize=(595, 842))
        c3.setFont("Helvetica", 11)
        for p in range(1, 4):
            c3.drawString(48, 760, f"CACHE_ISO_PAGE_{p} " + ("token " * 20))
            c3.showPage()
        c3.save()
        p3_bytes = buf_3p.getvalue()

        cfg_iso = DocRouterConfig(model_root=self.cfg.model_root, verify_manifest_sha256=False)
        r_iso = DocRouter(cfg_iso, _StubPool())  # type: ignore[arg-type]
        ra = r_iso.route_document(p3_bytes, "iso.pdf", "application/pdf")
        self.assertFalse(ra.cache_hit)
        self.assertEqual(len(ra.page_stats), 3)
        rb = r_iso.route_document(p3_bytes, "iso.pdf", "application/pdf")
        self.assertTrue(rb.cache_hit)
        cfg_iso.thresholds.pdf_max_pages = 2
        rc = r_iso.route_document(p3_bytes, "iso.pdf", "application/pdf")
        self.assertFalse(rc.cache_hit, "cache_key collided when pdf_max_pages changed!")
        self.assertEqual(len(rc.page_stats), 2)
        cfg_iso.thresholds.pdf_max_vlm_images = 4
        rd = r_iso.route_document(p3_bytes, "iso.pdf", "application/pdf")
        self.assertFalse(rd.cache_hit, "cache_key collided when pdf_max_vlm_images changed!")

        # Non-PDF warnings (XLSX >300 rows & >40 cols, CSV >400 rows, TXT >text_max_chars) with zero duplicate tail notes!
        cfg_np = DocRouterConfig(
            model_root=self.cfg.model_root,
            verify_manifest_sha256=False,
            text_max_chars=500,
        )
        r_np = DocRouter(cfg_np, _StubPool())  # type: ignore[arg-type]

        # 1. XLSX: 305 rows x 45 cols
        wb = Workbook()
        ws = wb.active
        ws.title = "WideTall"
        for ri in range(305):
            ws.append([f"r{ri}c{ci}" for ci in range(45)])
        x_io = io.BytesIO()
        wb.save(x_io)
        wb.close()
        b64_x = base64.b64encode(x_io.getvalue()).decode("ascii")
        rew_x, hdr_x = rewrite_inference_payload(
            {
                "model": "qwen4-35b-a3b-doc",
                "messages": [{
                    "role": "user",
                    "content": [{"type": "file", "file": {"filename": "big.xlsx", "file_data": f"data:application/vnd.openxmlformats-officedocument.spreadsheetml.sheet;base64,{b64_x}"}}],
                }],
            },
            "/v1/chat/completions",
            None,
            r_np,
            cfg_np,
        )
        self.assertEqual(hdr_x["X-Doc-Router-Warnings"], "2")
        x_parts = rew_x["messages"][0]["content"]
        self.assertEqual(len(x_parts), 2, f"XLSX should NOT append duplicate tail reminder after inline note: {len(x_parts)}")
        self.assertIn("超过 300 行上限", x_parts[0]["text"])
        self.assertIn("超过 40 列上限", x_parts[0]["text"])

        # 2. CSV: 405 rows
        csv_bytes = ("k,v\n" + "".join(f"row_{i},{i}\n" for i in range(405))).encode("utf-8")
        b64_csv = base64.b64encode(csv_bytes).decode("ascii")
        # Use larger text_max_chars so only CSV 400-row cap triggers
        cfg_csv = DocRouterConfig(model_root=self.cfg.model_root, verify_manifest_sha256=False, text_max_chars=200_000)
        r_csv = DocRouter(cfg_csv, _StubPool())  # type: ignore[arg-type]
        rew_csv, hdr_csv = rewrite_inference_payload(
            {
                "model": "qwen4-35b-a3b-doc",
                "messages": [{
                    "role": "user",
                    "content": [{"type": "file", "file": {"filename": "tall.csv", "file_data": f"data:text/csv;base64,{b64_csv}"}}],
                }],
            },
            "/v1/chat/completions",
            None,
            r_csv,
            cfg_csv,
        )
        self.assertEqual(hdr_csv["X-Doc-Router-Warnings"], "1")
        csv_parts = rew_csv["messages"][0]["content"]
        self.assertIn("超过 400 行上限", csv_parts[0]["text"])
        self.assertIn("已读入部分", csv_parts[-1]["text"])

        # 3. TXT: > text_max_chars=500
        txt_bytes = ("A" * 900).encode("utf-8")
        b64_t = base64.b64encode(txt_bytes).decode("ascii")
        rew_t, hdr_t = rewrite_inference_payload(
            {
                "model": "qwen4-35b-a3b-doc",
                "messages": [{
                    "role": "user",
                    "content": [{"type": "file", "file": {"filename": "long.txt", "file_data": f"data:text/plain;base64,{b64_t}"}}],
                }],
            },
            "/v1/chat/completions",
            None,
            r_np,
            cfg_np,
        )
        self.assertEqual(hdr_t["X-Doc-Router-Warnings"], "1")
        t_parts = rew_t["messages"][0]["content"]
        self.assertEqual(len(t_parts), 2, "TXT should NOT append duplicate tail reminder after inline note!")
        self.assertIn("字符上限", t_parts[0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
