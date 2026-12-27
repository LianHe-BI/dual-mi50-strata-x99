"""Thread-safe, lazy-loaded, strictly offline ONNX neural engine pool (PP-DocLayoutV3 + PP-OCRv5/v6 + SLANetPlus).

Zero runtime network downloads:
- Verifies local model files exist AND match MANIFEST.json SHA-256 digests at startup.
- Tracks active in-flight inferences so idle unloading never races with active work.
"""
from __future__ import annotations

import gc
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

import numpy as np
import psutil

from config import DocRouterConfig
from native_parsers import rows_to_markdown_table


class DocBudgetExceededError(Exception):
    """Raised when a document parsing or neural routing step exceeds its monotonic wall-clock deadline."""


os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("DISABLE_MODEL_SOURCE_CHECK", "1")


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(131072), b""):
            h.update(chunk)
    return h.hexdigest()


def _box_xyxy(box: Any) -> tuple[float, float, float, float]:
    arr = np.asarray(box, dtype=np.float32)
    if arr.ndim == 2 and arr.shape[1] == 2:
        return float(np.min(arr[:, 0])), float(np.min(arr[:, 1])), float(np.max(arr[:, 0])), float(np.max(arr[:, 1]))
    flat = arr.reshape(-1)
    if len(flat) == 8:
        return float(np.min(flat[0::2])), float(np.min(flat[1::2])), float(np.max(flat[0::2])), float(np.max(flat[1::2]))
    return float(flat[0]), float(flat[1]), float(flat[2]), float(flat[3])


def _ioa_box_in_region(inner_xyxy: tuple[float, float, float, float], region_xyxy: tuple[float, float, float, float]) -> float:
    ix1 = max(inner_xyxy[0], region_xyxy[0])
    iy1 = max(inner_xyxy[1], region_xyxy[1])
    ix2 = min(inner_xyxy[2], region_xyxy[2])
    iy2 = min(inner_xyxy[3], region_xyxy[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area = max(1.0, (inner_xyxy[2] - inner_xyxy[0]) * (inner_xyxy[3] - inner_xyxy[1]))
    return inter / area


class OfflineEnginePool:
    def __init__(self, cfg: DocRouterConfig):
        self.cfg = cfg
        self._state_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._infer_sem = threading.Semaphore(max(1, cfg.max_concurrent_neural))
        self._layout: Any = None
        self._ocr: Any = None
        self._table: Any = None
        self._active_infers: int = 0
        self._last_used: float = 0.0
        self.manifest_verified: bool = False
        self._verify_offline_models()

    def _model_path(self, rel: str) -> Path:
        p = Path(self.cfg.model_root) / rel
        if not p.is_file() or p.stat().st_size < 1000:
            raise FileNotFoundError(f"Offline model missing or corrupted: {p}")
        return p

    def _verify_offline_models(self) -> None:
        active_rels = ["layout/pp_doc_layoutv3.onnx", "table/slanet-plus.onnx"]
        if self.cfg.ocr_use_cls:
            active_rels.append("ocr/ch_ppocr_mobile_v2.0_cls.onnx")
        if self.cfg.ocr_version == "ppocrv6":
            active_rels += ["ocr/ppocrv6_det_small.onnx", "ocr/ppocrv6_rec_small.onnx"]
        else:
            active_rels += ["ocr/ppocrv5_det_mobile.onnx", "ocr/ppocrv5_rec_mobile.onnx"]

        paths = {rel: self._model_path(rel) for rel in active_rels}
        self._layout_path = paths["layout/pp_doc_layoutv3.onnx"]
        self._table_path = paths["table/slanet-plus.onnx"]
        self._cls_path: Path | None = paths["ocr/ch_ppocr_mobile_v2.0_cls.onnx"] if self.cfg.ocr_use_cls else None
        if self.cfg.ocr_version == "ppocrv6":
            self._det_path = paths["ocr/ppocrv6_det_small.onnx"]
            self._rec_path = paths["ocr/ppocrv6_rec_small.onnx"]
        else:
            self._det_path = paths["ocr/ppocrv5_det_mobile.onnx"]
            self._rec_path = paths["ocr/ppocrv5_rec_mobile.onnx"]

        if self.cfg.verify_manifest_sha256:
            mp = Path(self.cfg.model_root) / "MANIFEST.json"
            if not mp.is_file():
                raise FileNotFoundError(f"Offline model MANIFEST.json missing: {mp}")
            manifest = json.loads(mp.read_text(encoding="utf-8"))
            models_map = manifest.get("models") or {}
            for rel, p in paths.items():
                entry = models_map.get(rel)
                if not entry or not entry.get("sha256"):
                    raise ValueError(f"MANIFEST.json missing checksum entry for active model {rel}")
                got = _sha256_file(p)
                if got != entry["sha256"]:
                    raise ValueError(f"SHA-256 mismatch for {rel}: got {got}, expected {entry['sha256']}")
            self.manifest_verified = True

    def loaded_engines(self) -> list[str]:
        with self._state_lock:
            out: list[str] = []
            if self._layout is not None:
                out.append("layout_v3")
            if self._ocr is not None:
                out.append(f"ocr_{self.cfg.ocr_version}")
            if self._table is not None:
                out.append("table_slanet_plus")
            return out

    def rss_mib(self) -> float:
        return round(psutil.Process().memory_info().rss / 1048576.0, 1)

    def _begin_infer(self) -> None:
        with self._state_lock:
            self._active_infers += 1
            self._last_used = time.monotonic()

    def _end_infer(self) -> None:
        with self._state_lock:
            self._active_infers = max(0, self._active_infers - 1)
            self._last_used = time.monotonic()

    def _get_layout(self):
        with self._state_lock:
            if self._layout is not None:
                return self._layout
        with self._init_lock:
            with self._state_lock:
                if self._layout is not None:
                    return self._layout
            from rapid_layout import EngineType, ModelType, RapidLayout, RapidLayoutInput

            use_ov = self.cfg.engine_backend == "openvino"
            etype = EngineType.OPENVINO if use_ov else EngineType.ONNXRUNTIME
            ecfg = (
                {
                    "device": "CPU",
                    "inference_num_threads": self.cfg.num_threads,
                    "performance_hint": "LATENCY",
                    "num_streams": 1,
                }
                if use_ov
                else {
                    "intra_op_num_threads": self.cfg.num_threads,
                    "inter_op_num_threads": 1,
                    "enable_cpu_mem_arena": False,
                    "use_cuda": False,
                }
            )
            eng = RapidLayout(
                RapidLayoutInput(
                    model_type=ModelType.PP_DOC_LAYOUTV3,
                    model_dir_or_path=str(self._layout_path),
                    engine_type=etype,
                    engine_cfg=ecfg,
                    conf_thresh=self.cfg.thresholds.layout_conf_thresh,
                )
            )
            with self._state_lock:
                self._layout = eng
                return eng

    def _get_ocr(self):
        with self._state_lock:
            if self._ocr is not None:
                return self._ocr
        with self._init_lock:
            with self._state_lock:
                if self._ocr is not None:
                    return self._ocr
            from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR

            use_ov = self.cfg.engine_backend == "openvino"
            etype = EngineType.OPENVINO if use_ov else EngineType.ONNXRUNTIME
            is_v6 = self.cfg.ocr_version == "ppocrv6"
            ver = OCRVersion.PPOCRV6 if is_v6 else OCRVersion.PPOCRV5
            mtype = ModelType.SMALL if is_v6 else ModelType.MOBILE
            params: dict[str, Any] = {
                "Global.use_cls": bool(self.cfg.ocr_use_cls),
                "Global.log_level": "warning",
                "Det.engine_type": etype,
                "Rec.engine_type": etype,
                "Det.ocr_version": ver,
                "Rec.ocr_version": ver,
                "Det.model_type": mtype,
                "Rec.model_type": mtype,
                "Det.model_path": str(self._det_path),
                "Rec.model_path": str(self._rec_path),
                "EngineConfig.onnxruntime.intra_op_num_threads": self.cfg.num_threads,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                "EngineConfig.onnxruntime.enable_cpu_mem_arena": False,
                "EngineConfig.openvino.inference_num_threads": self.cfg.num_threads,
                "EngineConfig.openvino.performance_hint": "LATENCY",
                "EngineConfig.openvino.num_streams": 1,
            }
            if self.cfg.ocr_use_cls and self._cls_path is not None:
                params["Cls.engine_type"] = etype
                params["Cls.model_path"] = str(self._cls_path)
            if self.cfg.ocr_rec_keys_path:
                params["Rec.rec_keys_path"] = str(self.cfg.ocr_rec_keys_path)
            eng = RapidOCR(params=params)
            with self._state_lock:
                self._ocr = eng
                return eng

    def _get_table(self):
        with self._state_lock:
            if self._table is not None:
                return self._table
        with self._init_lock:
            with self._state_lock:
                if self._table is not None:
                    return self._table
            from rapid_table import EngineType, ModelType, RapidTable, RapidTableInput

            eng = RapidTable(
                RapidTableInput(
                    model_type=ModelType.SLANETPLUS,
                    model_dir_or_path=str(self._table_path),
                    engine_type=EngineType.ONNXRUNTIME,
                    engine_cfg={
                        "intra_op_num_threads": self.cfg.num_threads,
                        "inter_op_num_threads": 1,
                        "enable_cpu_mem_arena": False,
                    },
                    use_ocr=False,
                )
            )
            with self._state_lock:
                self._table = eng
                return eng

    def maybe_unload_idle(self) -> bool:
        """Unload idle engines safely only when zero inferences are active. Run off the event loop!"""
        if self.cfg.idle_unload_s <= 0:
            return False
        with self._state_lock:
            if self._active_infers > 0:
                return False
            if self._layout is None and self._ocr is None and self._table is None:
                return False
            if (time.monotonic() - self._last_used) < self.cfg.idle_unload_s:
                return False
            old_refs = (self._layout, self._ocr, self._table)
            self._layout = None
            self._ocr = None
            self._table = None
        del old_refs
        gc.collect()
        return True

    def _acquire_infer_slot(self, deadline: float | None) -> None:
        if deadline is None:
            self._infer_sem.acquire()
            return
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise DocBudgetExceededError("wall_clock_deadline_before_infer")
        acquired = self._infer_sem.acquire(timeout=rem)
        if not acquired:
            raise DocBudgetExceededError("wall_clock_deadline_waiting_infer_sem")
        if time.monotonic() >= deadline:
            self._infer_sem.release()
            raise DocBudgetExceededError("wall_clock_deadline_after_acquire")

    def run_layout(
        self,
        img_bgr: np.ndarray,
        deadline: float | None = None,
    ) -> tuple[list[list[float]], list[str], list[float], float]:
        self._acquire_infer_slot(deadline)
        try:
            self._begin_infer()
            try:
                eng = self._get_layout()
                if deadline is not None and time.monotonic() >= deadline:
                    raise DocBudgetExceededError("wall_clock_deadline_after_layout_init")
                t0 = time.perf_counter()
                res = eng(img_bgr)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                boxes = [list(map(float, b[:4])) for b in (res.boxes or [])]
                names = [str(n) for n in (res.class_names or [])]
                scores = [float(s) for s in (res.scores or [])]
                return boxes, names, scores, round(dt_ms, 1)
            finally:
                self._end_infer()
        finally:
            self._infer_sem.release()

    def run_ocr(
        self,
        img_bgr: np.ndarray,
        deadline: float | None = None,
    ) -> tuple[list[np.ndarray], list[str], list[float], float]:
        self._acquire_infer_slot(deadline)
        try:
            self._begin_infer()
            try:
                eng = self._get_ocr()
                if deadline is not None and time.monotonic() >= deadline:
                    raise DocBudgetExceededError("wall_clock_deadline_after_ocr_init")
                t0 = time.perf_counter()
                res = eng(img_bgr)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                boxes = list(res.boxes) if getattr(res, "boxes", None) is not None else []
                txts = list(res.txts) if getattr(res, "txts", None) is not None else []
                scores = [float(s) for s in res.scores] if getattr(res, "scores", None) is not None else []
                return boxes, txts, scores, round(dt_ms, 1)
            finally:
                self._end_infer()
        finally:
            self._infer_sem.release()

    def run_table_markdown(
        self,
        table_crop_bgr: np.ndarray,
        rel_ocr_items: list[tuple[tuple[float, float, float, float], str, float]],
        deadline: float | None = None,
    ) -> tuple[str | None, float]:
        """Run SLANetPlus structure prediction and populate cells with already-computed OCR lines."""
        if table_crop_bgr is None or table_crop_bgr.size == 0:
            return None, 0.0
        self._acquire_infer_slot(deadline)
        try:
            self._begin_infer()
            try:
                eng = self._get_table()
                if deadline is not None and time.monotonic() >= deadline:
                    raise DocBudgetExceededError("wall_clock_deadline_after_table_init")
                t0 = time.perf_counter()
                res = eng(table_crop_bgr)
                dt_ms = (time.perf_counter() - t0) * 1000.0
            finally:
                self._end_infer()
        finally:
            self._infer_sem.release()

        cell_bboxes_list = getattr(res, "cell_bboxes", None)
        logic_points_list = getattr(res, "logic_points", None)
        if cell_bboxes_list is None or logic_points_list is None:
            return None, round(dt_ms, 1)
        if len(cell_bboxes_list) == 0 or len(logic_points_list) == 0:
            return None, round(dt_ms, 1)

        cell_bboxes = np.asarray(cell_bboxes_list[0])
        logic_points = np.asarray(logic_points_list[0])
        if cell_bboxes.ndim < 2 or logic_points.ndim != 2 or logic_points.shape[1] < 4:
            return None, round(dt_ms, 1)
        n_cells = min(len(cell_bboxes), len(logic_points))
        if n_cells == 0:
            return None, round(dt_ms, 1)

        logic_points = logic_points[:n_cells]
        cell_bboxes = cell_bboxes[:n_cells]
        max_r = int(np.max(logic_points[:, 1])) + 1
        max_c = int(np.max(logic_points[:, 3])) + 1
        if max_r <= 0 or max_c <= 0 or max_r > 200 or max_c > 60:
            return None, round(dt_ms, 1)

        grid: list[list[list[tuple[float, float, str]]]] = [[[] for _ in range(max_c)] for _ in range(max_r)]
        cell_xyxys = [_box_xyxy(cb) for cb in cell_bboxes]
        non_empty_rel = 0
        placed_rel = 0

        for oxy, txt, _sc in rel_ocr_items:
            if not str(txt or "").strip():
                continue
            non_empty_rel += 1
            best_idx = -1
            best_score = 0.0
            cx = (oxy[0] + oxy[2]) * 0.5
            cy = (oxy[1] + oxy[3]) * 0.5
            for idx, cxy in enumerate(cell_xyxys):
                ioa = _ioa_box_in_region(oxy, cxy)
                inside = cxy[0] <= cx <= cxy[2] and cxy[1] <= cy <= cxy[3]
                sc = ioa + (0.25 if inside else 0.0)
                if sc > best_score:
                    best_score = sc
                    best_idx = idx
            if 0 <= best_idx < n_cells and best_score >= 0.15:
                r0 = int(logic_points[best_idx][0])
                c0 = int(logic_points[best_idx][2])
                if 0 <= r0 < max_r and 0 <= c0 < max_c:
                    grid[r0][c0].append((oxy[1], oxy[0], txt))
                    placed_rel += 1

        # Reject partial/collapsed table predictions (e.g. SLANetPlus dropping a column on borderless tables)
        # so router.py triggers lossless OCR lines + clean RGB table_fallback crop!
        if non_empty_rel >= 4 and (placed_rel / float(non_empty_rel)) < self.cfg.thresholds.table_min_ocr_coverage:
            return None, round(dt_ms, 1)

        rows_str: list[list[str]] = []
        filled = 0
        for r in range(max_r):
            row_vals: list[str] = []
            for c in range(max_c):
                items = sorted(grid[r][c], key=lambda x: (round(x[0] / 8.0), x[1]))
                val = " ".join(t for _, _, t in items).strip()
                if val:
                    filled += 1
                row_vals.append(val)
            rows_str.append(row_vals)

        if filled == 0:
            return None, round(dt_ms, 1)
        md = rows_to_markdown_table(rows_str)
        return (md or None), round(dt_ms, 1)


def read_manifest_summary(model_root: str | Path) -> dict[str, Any]:
    mp = Path(model_root) / "MANIFEST.json"
    if not mp.is_file():
        return {"present": False}
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
        return {
            "present": True,
            "file_count": len(data.get("models", {})),
            "total_mib": round(data.get("total_bytes", 0) / 1048576.0, 2),
        }
    except Exception as e:
        return {"present": True, "error": str(e)}
