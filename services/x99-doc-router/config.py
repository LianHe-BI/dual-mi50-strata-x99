"""Configuration for x99-doc-router (100% offline CPU document deconstruction & adaptive vision router)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOG = logging.getLogger("x99-doc-router")


@dataclass
class RouterThresholds:
    # Tier 0: Native PDF digital-page & budget thresholds
    pdf_min_text_chars: int = 80
    pdf_max_gibberish_ratio: float = 0.05
    pdf_max_full_image_coverage: float = 0.75
    pdf_render_dpi: int = 200
    pdf_render_max_dim: int = 2400
    pdf_hard_max_pages: int = 500
    pdf_max_pages: int | None = None  # Deprecated optional hard cap (None/<=0 = budget-driven mode)
    pdf_max_text_chars: int = 120_000
    pdf_max_render_pages: int = 24
    pdf_max_vlm_images: int = 16
    pdf_max_candidate_images: int = 64
    pdf_max_parse_s: float = 20.0
    doc_max_wall_s: float = 60.0
    request_max_vlm_images: int = 24
    pdf_lock_chunk_pages: int = 8
    pdf_sparse_max_img_cov: float = 0.05
    pdf_sparse_max_paths: int = 40
    pdf_sparse_max_path_segments: int = 200
    pdf_blank_max_paths: int = 8
    pdf_dropped_img_fallback_cov: float = 0.15
    pdf_max_paths_per_page: int = 5000
    pdf_vector_chart_min_paths: int = 25
    pdf_vector_chart_min_segments: int = 80
    pdf_vector_chart_min_area_ratio: float = 0.04
    pdf_max_vector_charts_per_page: int = 2
    pdf_embed_max_dim: int = 2400
    native_embed_min_w: int = 240
    native_embed_min_h: int = 180

    # Tier 0: PDFium booktabs header/footer & 2-column prose guard thresholds
    booktabs_header_y_ratio: float = 0.14
    booktabs_footer_y_ratio: float = 0.84
    booktabs_edge_gap_pt: float = 85.0
    booktabs_edge_gap_ratio: float = 0.10
    booktabs_2rule_max_height_ratio: float = 0.50
    booktabs_2rule_2col_max_med_cell_len: int = 36

    # Tier 1: Zero-model image fast-path (x99-ts calibrated: 800x480 cold ~3.0s / .sve 0.072s)
    small_image_max_pixels: int = 650_000
    small_image_max_side: int = 1024
    tiny_min_side: int = 320

    # Tier 2: Layout V3 + OpenCV quality calibrated thresholds (measured on Haswell AVX2)
    layout_conf_thresh: float = 0.35
    dark_ui_max_luma: float = 60.0
    dark_ui_max_text_area: float = 0.25
    pure_figure_min_area: float = 0.65
    min_layout_mean_conf: float = 0.45
    diagram_max_text_area: float = 0.22
    diagram_landscape_ratio: float = 1.35

    dense_doc_min_pixels: int = 1_200_000
    dense_doc_min_text_area: float = 0.22
    dense_doc_min_text_boxes: int = 6
    dense_doc_small_line_h_ratio: float = 0.018

    batch_min_images: int = 4
    batch_min_text_area: float = 0.20
    batch_min_luma: float = 80.0

    # Dual-channel degradation thresholds (skew / uneven shadow / isolated impulse noise)
    skew_trigger_deg: float = 2.5
    shadow_std_trigger: float = 22.0
    salt_pepper_trigger: float = 0.0012
    degraded_min_text_area: float = 0.18

    # Chart cropping & multi-crop latency-inversion guard
    crop_merge_gap_ratio: float = 0.04
    crop_pad_ratio: float = 0.03
    max_crops_per_page: int = 3
    max_crop_dim: int = 1024
    min_crop_w: int = 140
    min_crop_h: int = 100
    multi_fig_min_text_area: float = 0.08
    inversion_min_crops: int = 4
    inversion_min_fig_area: float = 0.55
    inversion_max_text_area: float = 0.20

    # Table structure integrity & Tier 3 low-confidence safety net fallback
    table_min_ocr_coverage: float = 0.85
    degraded_table_attach_min_lines: int = 12
    fallback_min_ocr_conf: float = 0.72
    fallback_min_chars_for_dense: int = 15

    def __post_init__(self) -> None:
        self.pdf_min_text_chars = max(1, int(self.pdf_min_text_chars))
        self.pdf_max_gibberish_ratio = max(0.0, min(1.0, float(self.pdf_max_gibberish_ratio)))
        self.pdf_max_full_image_coverage = max(0.05, min(1.0, float(self.pdf_max_full_image_coverage)))
        self.pdf_render_dpi = max(72, min(600, int(self.pdf_render_dpi)))
        self.pdf_render_max_dim = max(256, int(self.pdf_render_max_dim))
        self.pdf_hard_max_pages = max(1, int(self.pdf_hard_max_pages))
        if self.pdf_max_pages is not None:
            mp = int(self.pdf_max_pages)
            self.pdf_max_pages = mp if mp > 0 else None
        self.pdf_max_text_chars = max(100, int(self.pdf_max_text_chars))
        self.pdf_max_render_pages = max(0, int(self.pdf_max_render_pages))
        self.pdf_max_vlm_images = max(0, int(self.pdf_max_vlm_images))
        self.pdf_max_candidate_images = max(0, int(self.pdf_max_candidate_images))
        self.pdf_max_parse_s = max(0.0, float(self.pdf_max_parse_s))
        self.doc_max_wall_s = max(0.0, float(self.doc_max_wall_s))
        self.request_max_vlm_images = max(0, int(self.request_max_vlm_images))
        self.pdf_lock_chunk_pages = max(1, int(self.pdf_lock_chunk_pages))
        self.pdf_sparse_max_img_cov = max(0.0, min(1.0, float(self.pdf_sparse_max_img_cov)))
        self.pdf_sparse_max_paths = max(0, int(self.pdf_sparse_max_paths))
        self.pdf_sparse_max_path_segments = max(0, int(self.pdf_sparse_max_path_segments))
        self.pdf_blank_max_paths = max(0, int(self.pdf_blank_max_paths))
        self.pdf_dropped_img_fallback_cov = max(0.0, min(1.0, float(self.pdf_dropped_img_fallback_cov)))
        self.pdf_max_paths_per_page = max(100, int(self.pdf_max_paths_per_page))
        self.pdf_vector_chart_min_paths = max(1, int(self.pdf_vector_chart_min_paths))
        self.pdf_vector_chart_min_segments = max(1, int(self.pdf_vector_chart_min_segments))
        self.pdf_vector_chart_min_area_ratio = max(0.005, min(1.0, float(self.pdf_vector_chart_min_area_ratio)))
        self.pdf_max_vector_charts_per_page = max(0, int(self.pdf_max_vector_charts_per_page))
        self.pdf_embed_max_dim = max(256, int(self.pdf_embed_max_dim))
        self.native_embed_min_w = max(1, int(self.native_embed_min_w))
        self.native_embed_min_h = max(1, int(self.native_embed_min_h))

    def effective_pdf_page_limit(self) -> tuple[int, str]:
        """Return (page_limit, limit_kind) where limit_kind is 'pdf_max_pages' or 'pdf_hard_max_pages'."""
        if self.pdf_max_pages is not None and self.pdf_max_pages > 0 and self.pdf_max_pages <= self.pdf_hard_max_pages:
            return int(self.pdf_max_pages), "pdf_max_pages"
        return int(self.pdf_hard_max_pages), "pdf_hard_max_pages"

    def effective_pdf_budgets(self) -> dict[str, Any]:
        """Return resolved effective PDF & document budgets for /stats observability."""
        eff_pages, limit_kind = self.effective_pdf_page_limit()
        return {
            "effective_max_pages": eff_pages,
            "page_limit_mode": limit_kind,
            "pdf_hard_max_pages": self.pdf_hard_max_pages,
            "pdf_max_pages": self.pdf_max_pages,
            "pdf_max_text_chars": self.pdf_max_text_chars,
            "pdf_max_render_pages": self.pdf_max_render_pages,
            "pdf_max_vlm_images": self.pdf_max_vlm_images,
            "pdf_max_candidate_images": self.pdf_max_candidate_images,
            "pdf_max_parse_s": self.pdf_max_parse_s,
            "doc_max_wall_s": self.doc_max_wall_s,
            "request_max_vlm_images": self.request_max_vlm_images,
            "pdf_lock_chunk_pages": self.pdf_lock_chunk_pages,
        }


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_loopback_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"upstream_url must be a loopback http(s) URL for offline/SSRF safety, got: {url!r}")
    return url.strip().rstrip("/")


@dataclass
class DocRouterConfig:
    bind_host: str = "127.0.0.1"
    bind_port: int = 8095
    upstream_url: str = "http://127.0.0.1:8080"
    upstream_model: str = "qwen4-35b-a3b"
    exposed_models: list[str] = field(default_factory=lambda: ["qwen4-35b-a3b-doc"])

    model_root: str = field(default_factory=lambda: str(Path.home() / "strata-data/models/doc-router"))
    strata_vision_cache_index: str = field(
        default_factory=lambda: str(Path.home() / "strata-data/vision-cache-q4lite/index.json")
    )
    verify_manifest_sha256: bool = True

    # Neural runtime configuration (Haswell AVX2 calibrated: ORT 8T = 489-680 MiB total RSS)
    engine_backend: str = "onnxruntime"  # Strictly onnxruntime offline (OpenVINO omitted to avoid 2.7 GiB RSS & dict lookup)
    pdf_backend: str = "pypdfium2"       # "pypdfium2" (default, Apache-2.0/BSD) | "pdfplumber" (MIT) | "auto" | "pymupdf" (optional legacy)
    ocr_version: str = "ppocrv5"         # "ppocrv5" (cleaner mixed CJK+EN) or "ppocrv6"
    ocr_use_cls: bool = False            # Disabled by default: prevents 180-deg false flips on short math tokens like '<0.001'
    ocr_rec_keys_path: str | None = None
    num_threads: int = 8
    max_concurrent_neural: int = 1
    max_concurrent_requests: int = 4
    idle_unload_s: int = 600
    result_cache_size: int = 64
    result_cache_max_bytes: int = 64 * 1024 * 1024
    max_body_bytes: int = 64 * 1024 * 1024
    upstream_timeout_s: float = 900.0
    xlsx_max_rows_per_sheet: int = 300
    xlsx_max_cols_per_sheet: int = 40
    text_max_chars: int = 200_000

    thresholds: RouterThresholds = field(default_factory=RouterThresholds)

    def __post_init__(self) -> None:
        self.upstream_url = _validate_loopback_url(self.upstream_url)
        self.pdf_backend = self.pdf_backend.lower().strip()
        if self.pdf_backend not in ("auto", "pypdfium2", "pdfplumber", "pymupdf"):
            raise ValueError(f"Unsupported pdf_backend: {self.pdf_backend!r}")
        self.engine_backend = self.engine_backend.lower().strip()
        if self.engine_backend != "onnxruntime":
            if self.engine_backend == "openvino":
                if not self.ocr_rec_keys_path or not Path(self.ocr_rec_keys_path).is_file():
                    raise ValueError(
                        "engine_backend='openvino' requires an explicit local ocr_rec_keys_path "
                        "to prevent runtime dictionary downloads; use 'onnxruntime' (recommended)."
                    )
            else:
                raise ValueError(f"Unsupported engine_backend: {self.engine_backend!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "DocRouterConfig":
        cfg_path = Path(
            path
            or os.environ.get("DOC_ROUTER_CONFIG")
            or (Path.home() / "services/x99-doc-router/config.json")
        )
        raw: dict[str, Any] = {}
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))

        th_field_names = {f.name for f in fields(RouterThresholds)}
        th_raw = raw.pop("thresholds", {})
        if not isinstance(th_raw, dict):
            th_raw = {}
        th_valid = {k: v for k, v in th_raw.items() if k in th_field_names}
        thresholds = RouterThresholds(**th_valid)
        if th_raw.get("pdf_max_pages") is not None:
            try:
                legacy_cap = int(th_raw["pdf_max_pages"])
            except (TypeError, ValueError):
                legacy_cap = 0
            if legacy_cap > 0:
                _LOG.warning(
                    "Deprecated threshold 'pdf_max_pages=%d' loaded from %s; "
                    "set 'pdf_max_pages': null to enable budget-driven PDF limits "
                    "(pdf_hard_max_pages=%d, pdf_max_text_chars=%d, pdf_max_vlm_images=%d).",
                    legacy_cap,
                    cfg_path,
                    thresholds.pdf_hard_max_pages,
                    thresholds.pdf_max_text_chars,
                    thresholds.pdf_max_vlm_images,
                )

        cfg_field_names = {f.name for f in fields(cls) if f.name != "thresholds"}
        cfg_valid = {k: v for k, v in raw.items() if k in cfg_field_names}

        # Environment overrides before validation
        if os.environ.get("DOC_ROUTER_HOST"):
            cfg_valid["bind_host"] = os.environ["DOC_ROUTER_HOST"]
        if os.environ.get("DOC_ROUTER_PORT"):
            cfg_valid["bind_port"] = int(os.environ["DOC_ROUTER_PORT"])
        if os.environ.get("DOC_ROUTER_UPSTREAM_URL"):
            cfg_valid["upstream_url"] = os.environ["DOC_ROUTER_UPSTREAM_URL"].rstrip("/")
        if os.environ.get("DOC_ROUTER_UPSTREAM_MODEL"):
            cfg_valid["upstream_model"] = os.environ["DOC_ROUTER_UPSTREAM_MODEL"]
        if os.environ.get("DOC_ROUTER_MODEL_ROOT"):
            cfg_valid["model_root"] = os.environ["DOC_ROUTER_MODEL_ROOT"]
        if os.environ.get("DOC_ROUTER_THREADS"):
            cfg_valid["num_threads"] = max(1, int(os.environ["DOC_ROUTER_THREADS"]))
        if os.environ.get("DOC_ROUTER_OCR_VERSION"):
            cfg_valid["ocr_version"] = os.environ["DOC_ROUTER_OCR_VERSION"].lower()
        if os.environ.get("DOC_ROUTER_PDF_BACKEND"):
            cfg_valid["pdf_backend"] = os.environ["DOC_ROUTER_PDF_BACKEND"].lower()
        if os.environ.get("DOC_ROUTER_IDLE_UNLOAD_S"):
            cfg_valid["idle_unload_s"] = max(0, int(os.environ["DOC_ROUTER_IDLE_UNLOAD_S"]))

        return cls(**cfg_valid, thresholds=thresholds)
