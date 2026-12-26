"""Comprehensive offline + ASGI test suite for x99-doc-router.

Runs on x99-ts with full 4-API socket airgap enforcement (`connect`, `connect_ex`, `sendto`, `getaddrinfo`),
self-contained fixture generation (no external dependency on /tmp), real ONNX end-to-end validation,
and full HTTP/SSE/security/error regression coverage for app.py.
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import socket
import sys
import tempfile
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

from app import create_app
from config import DocRouterConfig
from engines import OfflineEnginePool
from image_preprocess import ImageQualityMetrics, merge_figure_and_caption_boxes
from native_parsers import ExtractedImage, detect_file_kind
from openai_proxy import rewrite_inference_payload
from router import DocRouter, decide_tier2_route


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

        # P2-1: MANIFEST.json SHA-256 mismatch MUST fail startup
        with tempfile.TemporaryDirectory(prefix="x99_bad_manifest_") as td:
            td_p = Path(td)
            for rel in (
                "layout/pp_doc_layoutv3.onnx",
                "table/slanet-plus.onnx",
                "ocr/ch_ppocr_mobile_v2.0_cls.onnx",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
