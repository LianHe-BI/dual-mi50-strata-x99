#!/usr/bin/env python3
"""
x99-monitor: Zero-interference read-only observability server for x99 dual-MI50 inference host.
- Reads Strata :8080 (/health, /metrics) over loopback HTTP
- Reads New API SQLite (one-api.db) strictly in read-only URI mode with column allowlists (ZERO secrets)
- Reads AMD MI50 GPU & host metrics directly from Linux sysfs /proc (ZERO GPU overhead)
- Reads Tailscale peer mesh status (read-only CLI, no keys)
- Binds strictly to MONITOR_BIND (default 127.0.0.1:8090; set Tailscale IP via env), never 0.0.0.0
"""

from collections import OrderedDict, deque
from datetime import datetime, timezone, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import glob
import gzip
import json
import math
import os
import re
import signal
import socket
import sqlite3
from statistics import median
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CST = timezone(timedelta(hours=8))

BIND_HOST = os.environ.get("MONITOR_BIND", "127.0.0.1")
BIND_PORT = int(os.environ.get("MONITOR_PORT", "8090"))
STRATA_BASE = os.environ.get("STRATA_BASE", "http://127.0.0.1:8080").rstrip("/")
NEWAPI_BASE = os.environ.get("NEWAPI_BASE", "http://127.0.0.1:3000").rstrip("/")
TAP_BASE = os.environ.get("TAP_BASE", "http://127.0.0.1:3009").rstrip("/")
NEWAPI_DB = os.environ.get("NEWAPI_DB", os.path.expanduser("~/services/new-api/data/one-api.db"))
DATA_DIR = os.environ.get("DATA_DIR", os.path.expanduser("~/strata-data"))
DRM_ROOT = os.environ.get("DRM_ROOT", "/sys/class/drm")
KFD_NODES_ROOT = os.environ.get("KFD_NODES_ROOT", "/sys/class/kfd/kfd/topology/nodes")
VEGA20_DEV_IDS = {"0x66a0", "0x66a1", "0x66a2", "0x66a3", "0x66a7", "0x66af"}
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL_S", "2.5"))
FAST_POLL_INTERVAL = 0.5
MIN_POLL_INTERVAL = 0.05
FAST_SAMPLE_LEASE_S = 4.0
HISTORY_WINDOW_S = 360.0
STATIC_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(STATIC_DIR, "index.html")

# ---- Power & Energy Metering ----
# Keep wall-power estimates separate from the original GPU-only energy history.
STATE_PATH = os.environ.get("POWER_WHOLE_MACHINE_STATE_PATH") or os.path.join(STATIC_DIR, "power-machine-state.json")
RAPL_SAMPLE_PATH = "/run/x99-monitor-power/rapl.json"
RAPL_MAX_AGE_S = 8.0
PRICE_PER_KWH = float(os.environ.get("PRICE_PER_KWH") or 0.0)     # CNY/kWh; 0 hides cost estimate
EXTRA_WATTS = max(0.0, float(os.environ.get("POWER_EXTRA_WATTS") or 30.0))  # Board, fans, storage, etc.
PSU_EFFICIENCY = float(os.environ.get("POWER_PSU_EFFICIENCY") or 0.85)
if not 0.0 < PSU_EFFICIENCY <= 1.0:
    raise ValueError("POWER_PSU_EFFICIENCY must be greater than 0 and at most 1")
ENERGY_SAVE_INTERVAL_S = float(os.environ.get("POWER_SAVE_INTERVAL_S") or 60.0)
ENERGY_MAX_GAP_S = 30.0                                           # Skip integration after downtime gaps

POWER_MIN_KEEP = 24 * 60 + 120      # Minute buckets: 26h (covers 1h / 1d views)
POWER_HOUR_KEEP = 30 * 24 + 48      # Hour buckets: 31d (covers 7d view)
POWER_DAY_KEEP = 400                # Day buckets: 400d (covers 30d view)
HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _cst_day_start(ts: float) -> int:
    """Return CST (UTC+8) midnight epoch seconds for timestamp ts."""
    off = 8 * 3600
    return ((int(ts) + off) // 86400) * 86400 - off


def _read_text(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _read_int(path: str):
    s = _read_text(path)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _machine_power(gpus):
    gpu_samples = [
        g["power_input_w"] if g["power_input_w"] is not None else g["power_avg_w"]
        for g in gpus
    ]
    gpu_w = sum(gpu_samples) if gpu_samples and None not in gpu_samples else None
    try:
        with open(RAPL_SAMPLE_PATH, encoding="utf-8") as f:
            rapl = json.load(f)
        if not 0 <= time.monotonic() - rapl["t_mono"] <= RAPL_MAX_AGE_S:
            rapl = {}
    except (OSError, ValueError, TypeError, KeyError):
        rapl = {}
    cpu_w = rapl.get("cpu_w")
    dram_w = rapl.get("dram_w")
    components = (gpu_w, cpu_w, dram_w)
    watts = (sum(components) + EXTRA_WATTS) / PSU_EFFICIENCY if None not in components else None
    return {
        "watts_now": round(watts, 1) if watts is not None else None,
        "gpu_w": round(gpu_w, 1) if gpu_w is not None else None,
        "cpu_w": cpu_w,
        "dram_w": dram_w,
        "extra_watts": EXTRA_WATTS,
        "psu_efficiency": PSU_EFFICIENCY,
    }


def _http_get_json(url: str, timeout: float = 2.0):
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "x99-monitor/1.0"})
    try:
        with HTTP_OPENER.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return True, resp.status, elapsed_ms, json.loads(body), None
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return False, 0, elapsed_ms, None, str(exc)


class EnergyMeter:
    """Integrates instantaneous power (W) into Wh buckets and persists state across restarts."""

    RANGES = {"1h": (60, "min"), "1d": (48, "half"), "7d": (84, "twohour"), "30d": (30, "day")}

    def __init__(self, state_path: str):
        self._path = state_path
        self._lock = threading.RLock()
        self._total_wh = 0.0
        self._today_wh = 0.0
        self._day = self._today_key()
        self._last_mono = None
        self._last_save = 0.0
        self._since = None
        self._reading = {"watts_now": None}
        self._window = deque()
        self._min_wh = {}
        self._hour_wh = {}
        self._day_wh = {}
        self._dirty = False
        self._load()

    @staticmethod
    def _today_key(ts=None):
        moment = ts if ts is not None else time.time()
        return datetime.fromtimestamp(moment, tz=CST).strftime("%Y-%m-%d")

    def _load(self):
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self._total_wh = max(0.0, float(saved.get("total_wh") or 0.0))
            self._today_wh = max(0.0, float(saved.get("today_wh") or 0.0))
            since = saved.get("since")
            self._since = float(since) if since is not None else None
            if (saved.get("day") or "") != self._day:
                self._today_wh = 0.0
            for field, target in (
                ("min_wh", self._min_wh),
                ("hour_wh", self._hour_wh),
                ("day_wh", self._day_wh),
            ):
                raw = saved.get(field)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        try:
                            fv = float(v or 0.0)
                        except (TypeError, ValueError):
                            continue
                        if fv > 0:
                            target[int(k)] = fv
        except (OSError, ValueError, TypeError):
            pass

    def update(self, reading):
        now_mono = time.monotonic()
        now_wall = time.time()
        w = reading["watts_now"]
        with self._lock:
            self._reading = reading
            if w is None:
                self._last_mono = None
                return
            if self._since is None:
                self._since = now_wall
                self._dirty = True
            if self._last_mono is not None:
                dt = now_mono - self._last_mono
                if 0.0 < dt <= ENERGY_MAX_GAP_S:
                    self._window.append((self._last_mono, now_mono, w))
                    wh = w * dt / 3600.0
                    self._total_wh += wh
                    day = self._today_key(now_wall)
                    if day != self._day:
                        self._day = day
                        self._today_wh = 0.0
                    self._today_wh += wh
                    self._bucket_add(wh, now_wall)
                    self._dirty = True
            self._last_mono = now_mono
            while self._window and self._window[0][1] <= now_mono - 900:
                self._window.popleft()
            need_save = self._dirty and (now_mono - self._last_save) >= ENERGY_SAVE_INTERVAL_S
        if need_save:
            self.save()

    def _bucket_add(self, wh: float, ts: float):
        minute = (int(ts) // 60) * 60
        hour = (int(ts) // 3600) * 3600
        day = _cst_day_start(ts)
        self._min_wh[minute] = self._min_wh.get(minute, 0.0) + wh
        self._hour_wh[hour] = self._hour_wh.get(hour, 0.0) + wh
        self._day_wh[day] = self._day_wh.get(day, 0.0) + wh
        self._prune()

    def _prune(self):
        for store, keep in (
            (self._min_wh, POWER_MIN_KEEP),
            (self._hour_wh, POWER_HOUR_KEEP),
            (self._day_wh, POWER_DAY_KEEP),
        ):
            if len(store) > keep:
                for key in sorted(store)[:-keep]:
                    store.pop(key, None)

    @staticmethod
    def _bucket_label(ts: int, gran: str) -> str:
        dt = datetime.fromtimestamp(ts, tz=CST)
        if gran == "day":
            return dt.strftime("%m-%d")
        if gran in ("hour", "twohour"):
            return dt.strftime("%m-%d %H 时")
        return dt.strftime("%H:%M")

    def series(self, rng: str = "1h") -> dict:
        norm_rng = rng if rng in self.RANGES else "1h"
        count, gran = self.RANGES[norm_rng]
        step = {"min": 60, "half": 1800, "hour": 3600, "twohour": 7200, "day": 86400}[gran]
        now = time.time()
        end = _cst_day_start(now) if gran == "day" else (int(now) // step) * step
        start = end - (count - 1) * step
        with self._lock:
            if gran in ("min", "half"):
                src = dict(self._min_wh)
            elif gran in ("hour", "twohour"):
                src = dict(self._hour_wh)
            else:
                src = dict(self._day_wh)

        agg = {}
        for ts, wh in src.items():
            b = ts if gran == "day" else (ts // step) * step
            if start <= b <= end:
                agg[b] = agg.get(b, 0.0) + wh

        buckets = []
        for i in range(count):
            b = start + i * step
            buckets.append({
                "t": b,
                "wh": round(agg[b], 3) if b in agg else None,
                "label": self._bucket_label(b, gran),
            })
        values = [b["wh"] for b in buckets if b["wh"] is not None]
        total = round(sum(values), 2)
        peak = round(max(values, default=0.0), 2)
        return {
            "range": norm_rng,
            "gran": gran,
            "step_s": step,
            "start": start,
            "end": end,
            "buckets": buckets,
            "total_wh": total,
            "peak_wh": peak,
        }

    def _avg(self, seconds: float):
        with self._lock:
            cutoff = time.monotonic() - seconds
            duration, watt_seconds = 0.0, 0.0
            for start, end, watts in reversed(self._window):
                if end <= cutoff:
                    break
                overlap = end - max(start, cutoff)
                duration += overlap
                watt_seconds += overlap * watts
            if duration:
                return round(watt_seconds / duration, 1)
            return self._reading["watts_now"] if self._last_mono is not None and self._last_mono >= cutoff else None

    def snapshot(self) -> dict:
        today_now = self._today_key()
        with self._lock:
            reading = self._reading
            total_kwh = round(self._total_wh / 1000.0, 6)
            today_wh = self._today_wh if self._day == today_now else 0.0
            today_kwh = round(today_wh / 1000.0, 6)
            day = today_now
            since = self._since
        price = PRICE_PER_KWH
        return {
            **reading,
            "avg_w_1m": self._avg(60),
            "avg_w_5m": self._avg(300),
            "avg_w_15m": self._avg(900),
            "total_kwh": total_kwh if since is not None else None,
            "today_kwh": today_kwh if since is not None else None,
            "day": day,
            "price_per_kwh": price,
            "cost_today": round(today_kwh * price, 3) if price > 0 and since is not None else None,
            "cost_total": round(total_kwh * price, 2) if price > 0 and since is not None else None,
            "since": int(since) if since is not None else None,
        }

    def save(self):
        with self._lock:
            if not self._dirty:
                return
            payload = {
                "total_wh": round(self._total_wh, 3),
                "today_wh": round(self._today_wh, 3),
                "day": self._day,
                "since": int(self._since) if self._since is not None else None,
                "updated": int(time.time()),
                "min_wh": {str(k): round(v, 3) for k, v in self._min_wh.items()},
                "hour_wh": {str(k): round(v, 3) for k, v in self._hour_wh.items()},
                "day_wh": {str(k): round(v, 3) for k, v in self._day_wh.items()},
            }
            tmp = self._path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
                os.replace(tmp, self._path)
            except OSError:
                return
            self._dirty = False
            self._last_save = time.monotonic()


ENERGY_METER = EnergyMeter(STATE_PATH)


def _format_model_phase(raw_phase, state: str, tool=None, is_batch: bool = False) -> str:
    st = (state or "").strip().lower()
    rp = (raw_phase or "").strip()
    rpl = rp.lower()
    if st in ("reading", "prefill") or rpl in ("reading the prompt", "prefill", "reading"):
        return "预填充中"
    if rpl in ("thinking", "reasoning"):
        return "思考中"
    if rpl in ("answering", "content"):
        return "作答中"
    if rpl.startswith("writing a tool call"):
        tname = tool or (rp.split(":", 1)[1].strip() if ":" in rp else "")
        return f"调工具 · {tname}" if tname else "调用工具中"
    if rpl == "tool call complete":
        return "工具调用完成"
    return "并发解码" if is_batch else "生成中"


def _task_progress(item, history):
    if item["kind"] != "running":
        return None
    prompt_total = item.get("prompt_total") or item.get("prompt_tokens") or 0
    prompt_size = item.get("prompt_tokens") or prompt_total
    generated = item.get("generated") or 0
    token_limit = item.get("max_tokens") or 0
    comparable = [
        row for row in history
        if prompt_size and prompt_size / 2 <= row["prompt_tokens"] <= prompt_size * 2
    ]
    reference = comparable if len(comparable) >= 3 else history
    outputs = sorted(row["output_tokens"] for row in reference if row["output_tokens"] > 0)
    output_target = outputs[math.ceil(len(outputs) * 0.75) - 1] if len(outputs) >= 3 else None
    if output_target is not None and generated >= output_target:
        longer = [length for length in outputs if length > generated]
        output_target = median(longer) if len(longer) >= 2 else None
    if output_target is not None and token_limit > 0:
        output_target = min(output_target, token_limit)
    decode_rates = [row["decode_tok_s"] for row in reference if row["decode_tok_s"] > 0]
    decode_rate = item.get("cur_tok_s") or item.get("avg_tok_s") or (median(decode_rates) if decode_rates else 0)
    has_output_target = output_target is not None and output_target > generated
    decode_left = (output_target - generated) / decode_rate if has_output_target and decode_rate > 0 else None
    reading = item.get("state") in ("reading", "prefill") or item.get("phase") == "prefill"
    if not reading:
        decoding = generated > 0 or item.get("state") in ("decode", "decoding", "generating")
        return {
            "stage": "decode" if decoding else "working",
            "percent": min(99, round(100 * generated / output_target)) if decoding and has_output_target else None,
            "estimated": True,
            "remaining_s": math.ceil(decode_left) if decoding and decode_left is not None else None,
            "eta_kind": "completion",
        }

    # Prefer a per-request token counter. Estimate from similar prompts if the engine has yet to publish one.
    read = item.get("prompt_read")
    measured = read is not None and prompt_total > 0
    percent = None
    prefill_left = None
    rate = item.get("prefill_tok_s") or 0
    if prompt_total > 0:
        durations = sorted(
            row["prompt_ms"] / 1000 * prompt_size / row["prompt_tokens"]
            for row in comparable if row["prompt_ms"] > 0 and row["prompt_tokens"] > 0
        )
        expected = durations[math.ceil(len(durations) * 0.75) - 1] if durations else None
        if measured:
            fraction = min(1.0, max(0.0, read / prompt_total))
            percent = 100 if fraction == 1 else min(99, round(100 * fraction))
            if rate > 0 and read > 0:
                prefill_left = max(0, prompt_total - read) / rate
            elif expected is not None:
                prefill_left = expected * (1 - fraction)
        elif expected is not None and item["elapsed_s"] < expected:
            percent = min(99, round(100 * item["elapsed_s"] / expected))
            prefill_left = expected - item["elapsed_s"]
    eta_kind = "first_token"
    if prefill_left is not None and decode_left is not None:
        prefill_left += decode_left
        eta_kind = "completion"
    return {
        "stage": "prefill",
        "percent": percent,
        "estimated": not measured,
        "remaining_s": math.ceil(prefill_left) if prefill_left is not None else None,
        "eta_kind": eta_kind,
    }


class TelemetryCollector:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._poll_wakeup = threading.Event()
        self._poll_thread = None
        self._fast_until = 0.0
        self._fast_interval = FAST_POLL_INTERVAL
        self._last_strata_poll = None
        self._strata_cache = None
        self._last_tap_poll = None
        self._tap_cache = None
        self._snapshot = {"ready": False, "ts": time.time()}
        self._snapshot_bytes = json.dumps(self._snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._snapshot_gz = gzip.compress(self._snapshot_bytes, compresslevel=6)
        self._history = deque(maxlen=math.ceil(HISTORY_WINDOW_S / min(POLL_INTERVAL, FAST_POLL_INTERVAL)) + 2)
        self._prev_cpu = None
        self._last_newapi_poll = None
        self._newapi_cache = {}
        self._newapi_alltime_key = None
        self._newapi_alltime_cache = None
        self._last_ts_poll = 0.0
        self._ts_cache = {"online": False, "self": None, "peers": [], "error": None}
        self._pp_anchor = {}
        self._strata_req_history = OrderedDict()
        self._strata_since = None
        self._index_bytes = b""
        self._index_gz = b""
        self._index_mtime = 0.0
        self._cpu_model = self._detect_cpu_model()
        self._reload_index()

    @staticmethod
    def _detect_cpu_model() -> str:
        raw_name = ""
        phys_cores = set()
        logical = 0
        cur_phys = None
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("model name") and ":" in line:
                        if not raw_name:
                            raw_name = line.split(":", 1)[1].strip()
                        logical += 1
                    elif line.startswith("physical id") and ":" in line:
                        cur_phys = line.split(":", 1)[1].strip()
                    elif line.startswith("core id") and ":" in line:
                        cid = line.split(":", 1)[1].strip()
                        if cur_phys is not None:
                            phys_cores.add((cur_phys, cid))
        except OSError:
            pass
        logical = logical or (os.cpu_count() or 0)
        name = re.sub(r"\(R\)|\(TM\)", "", raw_name)
        name = re.sub(r"\b(Intel|AMD|CPU)\b", "", name)
        name = re.sub(r"\s*@\s*[\d.]+\s*[GM]Hz\b", "", name, flags=re.I)
        name = re.sub(r"\s+", " ", name).strip() or "Unknown CPU"
        if phys_cores and logical:
            return f"{name} ({len(phys_cores)}C/{logical}T)"
        if logical:
            return f"{name} ({logical}T)"
        return name

    def _reload_index(self):
        try:
            st = os.stat(INDEX_PATH)
            if st.st_mtime != self._index_mtime:
                with open(INDEX_PATH, "rb") as f:
                    raw = f.read()
                self._index_bytes = raw
                self._index_gz = gzip.compress(raw, compresslevel=6)
                self._index_mtime = st.st_mtime
        except OSError:
            pass

    def get_index_bytes(self):
        self._reload_index()
        return self._index_bytes

    def get_index_payload(self, want_gzip: bool = False):
        self._reload_index()
        if want_gzip and self._index_gz:
            return self._index_gz, True
        return self._index_bytes, False

    def get_snapshot_json(self):
        with self._lock:
            return self._snapshot_bytes

    def get_snapshot_payload(self, want_gzip: bool = False):
        with self._lock:
            if want_gzip and self._snapshot_gz:
                return self._snapshot_gz, True
            return self._snapshot_bytes, False

    def request_fast_samples(self, interval_s=None):
        now = time.monotonic()
        if interval_s is None:
            interval_s = FAST_POLL_INTERVAL
        interval_s = max(MIN_POLL_INTERVAL, min(FAST_POLL_INTERVAL, float(interval_s)))
        with self._lock:
            was_fast = self._fast_until > now
            self._fast_until = now + FAST_SAMPLE_LEASE_S
            self._fast_interval = interval_s
        if not was_fast:
            self._poll_wakeup.set()

    def _sample_interval(self):
        with self._lock:
            if time.monotonic() < self._fast_until:
                return min(POLL_INTERVAL, max(MIN_POLL_INTERVAL, self._fast_interval))
            return POLL_INTERVAL

    def _read_cpu_pct(self):
        line = _read_text("/proc/stat")
        if not line:
            return None
        first = line.splitlines()[0].split()
        if len(first) < 8 or first[0] != "cpu":
            return None
        vals = [int(x) for x in first[1:9]]
        idle = vals[3] + vals[4]
        total = sum(vals)
        prev = self._prev_cpu
        self._prev_cpu = (idle, total)
        if prev is None:
            return 0.0
        d_idle = idle - prev[0]
        d_total = total - prev[1]
        if d_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)

    def _collect_host(self):
        cpu_pct = self._read_cpu_pct()
        loadavg = [0.0, 0.0, 0.0]
        la = _read_text("/proc/loadavg")
        if la:
            parts = la.split()
            if len(parts) >= 3:
                loadavg = [float(parts[0]), float(parts[1]), float(parts[2])]

        mem = {}
        mi = _read_text("/proc/meminfo")
        if mi:
            for line in mi.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    nums = v.strip().split()
                    if nums and nums[0].isdigit():
                        mem[k.strip()] = int(nums[0])  # KiB
        mem_total_gib = round(mem.get("MemTotal", 0) / 1048576.0, 2)
        mem_avail_gib = round(mem.get("MemAvailable", 0) / 1048576.0, 2)
        mem_used_gib = round(max(0.0, mem_total_gib - mem_avail_gib), 2)
        mem_cached_gib = round((mem.get("Cached", 0) + mem.get("Buffers", 0)) / 1048576.0, 2)
        mem_mlocked_gib = round(mem.get("Mlocked", 0) / 1048576.0, 2)
        swap_total_gib = round(mem.get("SwapTotal", 0) / 1048576.0, 2)
        swap_free_gib = round(mem.get("SwapFree", 0) / 1048576.0, 2)
        swap_used_gib = round(max(0.0, swap_total_gib - swap_free_gib), 2)

        disk = {"total_gib": 0.0, "used_gib": 0.0, "free_gib": 0.0, "pct": 0.0}
        try:
            sv = os.statvfs("/")
            total_b = sv.f_blocks * sv.f_frsize
            free_b = sv.f_bavail * sv.f_frsize
            used_b = total_b - sv.f_bfree * sv.f_frsize
            disk = {
                "total_gib": round(total_b / 1073741824.0, 1),
                "used_gib": round(used_b / 1073741824.0, 1),
                "free_gib": round(free_b / 1073741824.0, 1),
                "pct": round((used_b / total_b) * 100.0, 1) if total_b > 0 else 0.0,
            }
        except OSError:
            pass

        uptime_s = 0.0
        up = _read_text("/proc/uptime")
        if up:
            try:
                uptime_s = float(up.split()[0])
            except ValueError:
                pass

        # Collect real CPU temperatures (coretemp) and any motherboard fan tachometers from /sys/class/hwmon
        cpu_temp_pkg_c = None
        cpu_temp_core_max_c = None
        cpu_fan_rpm = None
        cpu_fan_pwm_pct = None
        nvme_temp_c = None
        for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            hw_name = _read_text(os.path.join(hw, "name")) or ""
            if hw_name == "coretemp":
                core_vals = []
                for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
                    val = _read_int(tf)
                    if val is None:
                        continue
                    c = round(val / 1000.0, 1)
                    lbl = _read_text(tf.replace("_input", "_label")) or ""
                    if "package" in lbl.lower():
                        cpu_temp_pkg_c = c
                    else:
                        core_vals.append(c)
                if core_vals:
                    cpu_temp_core_max_c = max(core_vals)
                    if cpu_temp_pkg_c is None:
                        cpu_temp_pkg_c = cpu_temp_core_max_c
            elif hw_name == "nvme":
                v = _read_int(os.path.join(hw, "temp1_input"))
                if v is not None:
                    nvme_temp_c = round(v / 1000.0, 1)
            elif hw_name not in ("amdgpu", "mt7921_phy0"):
                # Auto-detect motherboard SuperIO fan RPM/PWM (e.g. nct6779 on HUANANZHI X99-AD3)
                fan_files = sorted(
                    glob.glob(os.path.join(hw, "fan*_input")),
                    key=lambda p: int(os.path.basename(p)[3:-6]) if os.path.basename(p)[3:-6].isdigit() else 999,
                )
                matched_chan = None
                for ff in fan_files:
                    rpm = _read_int(ff)
                    if rpm and rpm > 0 and cpu_fan_rpm is None:
                        cpu_fan_rpm = rpm
                        chan = os.path.basename(ff)[3:-6]
                        if chan.isdigit():
                            matched_chan = chan
                        break
                if matched_chan and cpu_fan_pwm_pct is None:
                    pv = _read_int(os.path.join(hw, f"pwm{matched_chan}"))
                    if pv is not None and 0 <= pv <= 255:
                        cpu_fan_pwm_pct = round(pv / 255.0 * 100.0)
                if cpu_fan_pwm_pct is None:
                    for pf in sorted(glob.glob(os.path.join(hw, "pwm*"))):
                        base = os.path.basename(pf)
                        if not (base.startswith("pwm") and base[3:].isdigit()):
                            continue
                        pv = _read_int(pf)
                        if pv is not None and 0 <= pv <= 255:
                            cpu_fan_pwm_pct = round(pv / 255.0 * 100.0)
                            break

        return {
            "hostname": socket.gethostname(),
            "cpu_model": self._cpu_model,
            "cpu_pct": cpu_pct,
            "cpu_temp_pkg_c": cpu_temp_pkg_c,
            "cpu_temp_core_max_c": cpu_temp_core_max_c,
            "cpu_fan_rpm": cpu_fan_rpm,
            "cpu_fan_pwm_pct": cpu_fan_pwm_pct,
            "nvme_temp_c": nvme_temp_c,
            "loadavg": loadavg,
            "ram_total_gib": mem_total_gib,
            "ram_avail_gib": mem_avail_gib,
            "ram_used_gib": mem_used_gib,
            "ram_pct": round((mem_used_gib / mem_total_gib) * 100.0, 1) if mem_total_gib > 0 else 0.0,
            "ram_cached_gib": mem_cached_gib,
            "ram_mlocked_gib": mem_mlocked_gib,
            "swap_total_gib": swap_total_gib,
            "swap_free_gib": swap_free_gib,
            "swap_used_gib": swap_used_gib,
            "disk": disk,
            "uptime_s": int(uptime_s),
        }

    def _kfd_gpu_order(self):
        """Map KFD GPU unique_id (lowercase hex) / drm_render_minor -> 0-based HIP device index."""
        by_uid = {}
        by_minor = {}
        if not os.path.isdir(KFD_NODES_ROOT):
            return by_uid, by_minor
        node_dirs = []
        for name in os.listdir(KFD_NODES_ROOT):
            if name.isdigit():
                node_dirs.append((int(name), os.path.join(KFD_NODES_ROOT, name)))
        node_dirs.sort()
        hip_idx = 0
        for _, ndir in node_dirs:
            props_p = os.path.join(ndir, "properties")
            txt = _read_text(props_p)
            if not txt:
                continue
            props = {}
            for ln in txt.splitlines():
                parts = ln.split()
                if len(parts) >= 2:
                    props[parts[0]] = parts[1]
            try:
                simd = int(props.get("simd_count", "0"))
            except ValueError:
                simd = 0
            if simd <= 0:
                continue
            uid_raw = props.get("unique_id", "")
            if uid_raw.isdigit() and int(uid_raw) > 0:
                by_uid[f"{int(uid_raw):016x}"] = hip_idx
                by_uid[f"{int(uid_raw):x}"] = hip_idx
            rm_raw = props.get("drm_render_minor", "")
            if rm_raw.isdigit() and int(rm_raw) > 0:
                by_minor[int(rm_raw)] = hip_idx
            hip_idx += 1
        return by_uid, by_minor

    def _read_live_strata_proc_layout(self):
        """Read actual --layer-split / --config / --gpu from the running Strata process cmdline."""
        for pdir in glob.glob("/proc/[0-9]*"):
            try:
                raw = open(os.path.join(pdir, "cmdline"), "rb").read()
            except OSError:
                continue
            if not raw:
                continue
            args = [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]
            if not args or "--serve" not in args:
                continue
            exe_base = os.path.basename(args[0]).lower()
            if "strata" not in exe_base:
                continue
            split = None
            gpus_cfg = None
            cfg_path = None
            for i, tok in enumerate(args):
                nxt = args[i + 1] if i + 1 < len(args) else ""
                if tok == "--layer-split" and nxt.isdigit():
                    split = int(nxt)
                elif tok.startswith("--layer-split=") and tok.split("=", 1)[1].isdigit():
                    split = int(tok.split("=", 1)[1])
                elif tok == "--config" and nxt:
                    cfg_path = nxt
                elif tok.startswith("--config="):
                    cfg_path = tok.split("=", 1)[1]
                elif tok in ("--gpu", "--gpus") and nxt:
                    nums = [int(x) for x in re.split(r"[,\s]+", nxt) if x.isdigit()]
                    if len(nums) >= 2:
                        gpus_cfg = nums[:2]
            if cfg_path:
                host_cfg = cfg_path
                if host_cfg.startswith("/data/"):
                    host_cfg = os.path.join(DATA_DIR, host_cfg[len("/data/"):])
                if os.path.isfile(host_cfg):
                    try:
                        cfg = json.loads(_read_text(host_cfg) or "{}")
                        if gpus_cfg is None:
                            cg = cfg.get("gpu") if isinstance(cfg.get("gpu"), list) else cfg.get("gpus")
                            if isinstance(cg, list) and len(cg) >= 2:
                                gpus_cfg = [int(cg[0]), int(cg[1])]
                        if split is None:
                            ls_raw = str(cfg.get("layer_split", "")).strip()
                            if ls_raw.isdigit() and int(ls_raw) > 0:
                                split = int(ls_raw)
                    except Exception:
                        pass
            return {"split": split, "gpus": gpus_cfg or [0, 1]}
        return None

    def _read_active_route_layout(self, eng: dict, online: bool):
        if not online:
            return None
        eng = eng or {}
        proc_layout = self._read_live_strata_proc_layout()
        gpus_cfg = None
        split = None
        if proc_layout:
            gpus_cfg = proc_layout.get("gpus")
            split = proc_layout.get("split")

        # Fallback: inspect active profile config JSONs in DATA_DIR/config when /proc cmdline is inaccessible
        if split is None or gpus_cfg is None:
            cfg_candidates = []
            for pfile in ("current-q4lite-profile", "current-profile"):
                prof = (_read_text(os.path.join(DATA_DIR, pfile)) or "").strip()
                if not prof:
                    continue
                cfg_candidates.append(os.path.join(DATA_DIR, "config", f"strata-{prof}.json"))
                if prof == "tier-c-solo":
                    cfg_candidates.append(os.path.join(DATA_DIR, "config", "strata-coder-x99-p12-c-solo.json"))
                elif prof == "tier-d-par2":
                    cfg_candidates.append(os.path.join(DATA_DIR, "config", "strata-coder-x99-p12-d-par2.json"))
            cfg_candidates.extend(sorted(glob.glob(os.path.join(DATA_DIR, "config", "strata-*.json"))))
            for cp in cfg_candidates:
                if not os.path.isfile(cp):
                    continue
                try:
                    cfg = json.loads(_read_text(cp) or "{}")
                    if gpus_cfg is None:
                        cg = cfg.get("gpu") if isinstance(cfg.get("gpu"), list) else cfg.get("gpus")
                        if isinstance(cg, list) and len(cg) >= 2:
                            gpus_cfg = [int(cg[0]), int(cg[1])]
                    if split is None:
                        ls_raw = str(cfg.get("layer_split", "")).strip()
                        if ls_raw.isdigit() and int(ls_raw) > 0:
                            split = int(ls_raw)
                    if split is not None and gpus_cfg is not None:
                        break
                except Exception:
                    continue

        if gpus_cfg is None:
            gpus_cfg = [0, 1]

        exp_p = int(eng.get("expert_slots_primary") or 0)
        exp_tot = int(eng.get("expert_slots") or 0)
        exp_s = max(0, exp_tot - exp_p) if (exp_p > 0 and exp_tot > exp_p) else 0
        drafting = str(eng.get("drafting") or "").strip()
        draft_tag = f" + {drafting.upper()}" if (drafting and drafting.lower() not in ("none", "off")) else ""
        s0_exp = f" ({exp_p:,} Exp)" if exp_p > 0 else ""
        s1_exp = f" ({exp_s:,} Exp)" if exp_s > 0 else ""

        if split is not None and split > 0:
            stage0 = f"Stage 0 · Layers 0–{split - 1}{s0_exp}"
            stage1 = f"Stage 1 · Layers {split}+{s1_exp}{draft_tag}"
        else:
            stage0 = f"Stage 0{s0_exp}"
            stage1 = f"Stage 1{s1_exp}{draft_tag}"
        return {
            "gpu_a": gpus_cfg[0],
            "gpu_b": gpus_cfg[1],
            "split": split,
            "stage0": stage0,
            "stage1": stage1,
        }

    def _collect_gpus(self):
        gpus = []
        by_uid, by_minor = self._kfd_gpu_order()
        card_entries = []
        if os.path.isdir(DRM_ROOT):
            for name in os.listdir(DRM_ROOT):
                if name.startswith("card") and name[4:].isdigit():
                    card_entries.append((int(name[4:]), name))
        card_entries.sort()

        for _, card in card_entries:
            dev = os.path.join(DRM_ROOT, card, "device")
            if not os.path.isdir(dev):
                continue
            vend = (_read_text(os.path.join(dev, "vendor")) or "").strip().lower()
            if vend and vend != "0x1002":
                continue
            devid = (_read_text(os.path.join(dev, "device")) or "").strip().lower()
            if devid and devid not in VEGA20_DEV_IDS:
                continue
            if not os.path.isfile(os.path.join(dev, "mem_info_vram_total")):
                continue
            busy = _read_int(os.path.join(dev, "gpu_busy_percent"))
            vram_used = _read_int(os.path.join(dev, "mem_info_vram_used")) or 0
            vram_total = _read_int(os.path.join(dev, "mem_info_vram_total")) or 0
            vram_used_mib = round(vram_used / 1048576.0, 0)
            vram_total_mib = round(vram_total / 1048576.0, 0)
            vram_pct = round((vram_used / vram_total) * 100.0, 1) if vram_total > 0 else 0.0
            hw_dirs = sorted(glob.glob(os.path.join(dev, "hwmon/hwmon*")))
            hw = hw_dirs[0] if hw_dirs else ""

            def mdeg(name):
                v = _read_int(os.path.join(hw, name)) if hw else None
                return round(v / 1000.0, 1) if v is not None else None

            def uwatt(name):
                v = _read_int(os.path.join(hw, name)) if hw else None
                return round(v / 1000000.0, 1) if v is not None else None

            pwm = _read_int(os.path.join(hw, "pwm1")) if hw else None
            pwm_pct = round(pwm / 255.0 * 100.0) if pwm is not None else None
            fan_rpm = _read_int(os.path.join(hw, "fan1_input")) if hw else None
            if fan_rpm is not None and fan_rpm <= 0:
                fan_rpm = None
            # MI50 (Vega 20) exposes power1_input (PPT in uW) rather than power1_average; read both
            power_avg = uwatt("power1_average")
            power_now = uwatt("power1_input")
            uid_raw = (_read_text(os.path.join(dev, "unique_id")) or "").strip().lower()
            if uid_raw.startswith("0x"):
                uid_raw = uid_raw[2:]
            uid_lc = "".join(ch for ch in uid_raw if ch in "0123456789abcdef")
            hip_idx = by_uid.get(uid_lc)
            if hip_idx is None and uid_lc:
                hip_idx = by_uid.get(uid_lc.lstrip("0") or "0")
            if hip_idx is None:
                for rd in sorted(glob.glob(os.path.join(dev, "drm/renderD*"))):
                    bn = os.path.basename(rd)
                    if bn.startswith("renderD") and bn[7:].isdigit():
                        hip_idx = by_minor.get(int(bn[7:]))
                        if hip_idx is not None:
                            break
            idx = len(gpus)
            vram_gb = int(round(vram_total_mib / 1024.0)) if vram_total_mib > 0 else 0
            prod_name = (_read_text(os.path.join(dev, "product_name")) or "").strip()
            if prod_name:
                gpu_name = f"{prod_name} {vram_gb}GB" if (vram_gb and f"{vram_gb}GB" not in prod_name.upper()) else prod_name
            elif devid in VEGA20_DEV_IDS:
                gpu_name = f"MI50 {vram_gb}GB (Vega 20)" if vram_gb else "MI50 (Vega 20)"
            else:
                gpu_name = f"AMD GPU {vram_gb}GB ({devid or card})"
            short_name = prod_name.split()[0] if prod_name else ("MI50" if devid in VEGA20_DEV_IDS else "GPU")
            gpus.append({
                "index": idx,
                "hip_index": hip_idx,
                "card": card,
                "name": gpu_name,
                "short_name": short_name,
                "role": f"{short_name} ({card})",
                "unique_id_tail": uid_lc[-6:] if len(uid_lc) >= 6 else uid_lc,
                "busy_pct": busy if busy is not None else 0,
                "vram_used_mib": int(vram_used_mib),
                "vram_total_mib": int(vram_total_mib),
                "vram_pct": vram_pct,
                "temp_edge_c": mdeg("temp1_input"),
                "temp_junc_c": mdeg("temp2_input"),
                "temp_mem_c": mdeg("temp3_input"),
                "power_avg_w": power_avg if power_avg is not None else power_now,
                "power_input_w": power_now,
                "power_cap_w": uwatt("power1_cap"),
                "pwm_pct": pwm_pct,
                "fan_rpm": fan_rpm,
            })
        return gpus

    def _collect_strata(self):
        ok_h, _, lat_h, health, err_h = _http_get_json(f"{STRATA_BASE}/health", timeout=2.0)
        ok_m, _, lat_m, metrics, err_m = _http_get_json(f"{STRATA_BASE}/metrics", timeout=2.5)
        ok_t, _, _, telemetry, _ = _http_get_json(f"{STRATA_BASE}/v1/telemetry", timeout=2.0)
        if not ok_m or not isinstance(metrics, dict):
            return {
                "online": ok_h,
                "latency_ms": lat_h,
                "error": err_m or err_h,
                "health": health or {},
                "engine": {},
                "live": {"state": "offline"},
                "work": {},
                "conversation_cache": {},
                "totals": {},
                "requests": [],
            }

        eng = metrics.get("engine") or {}
        live = metrics.get("live") or {}
        cc = metrics.get("conversation_cache") or {}
        tot = metrics.get("totals") or {}
        reqs = metrics.get("requests") or []
        work = (telemetry.get("work") or {}) if (ok_t and isinstance(telemetry, dict)) else {}

        # Derive clean summary KPIs from totals
        decode_ms = float(tot.get("decode_ms") or 0.0)
        prompt_ms = float(tot.get("prompt_ms") or 0.0)
        out_tok = int(tot.get("output_tokens") or 0)
        in_tok = int(tot.get("prompt_tokens") or 0)
        reused_tok = int(tot.get("reused") or 0)
        d_off = int(tot.get("drafts_offered") or 0)
        d_acc = int(tot.get("drafts_accepted") or 0)

        avg_decode_tps = round(out_tok / (decode_ms / 1000.0), 1) if decode_ms > 0 else 0.0
        avg_prefill_tps = round(max(0, in_tok - reused_tok) / (prompt_ms / 1000.0), 1) if prompt_ms > 0 else 0.0
        draft_accept_pct = round((d_acc / d_off) * 100.0, 1) if d_off > 0 else 0.0

        # Average expert hit rate across recent requests; 100% VRAM-resident zero-doorbell graphs skip host hit counters
        hit_vals = [float(r["hit_rate"]) for r in reqs if r.get("hit_rate") is not None]
        avg_hit_pct = round(sum(hit_vals) / len(hit_vals) * 100.0, 1) if hit_vals else 0.0
        _exp_slots = int(eng.get("expert_slots") or 0)
        _exp_total = int(eng.get("experts") or 0)
        if avg_hit_pct == 0.0 and _exp_slots > 0 and _exp_total > 0 and _exp_slots >= _exp_total:
            avg_hit_pct = 100.0

        tot_since = float(tot.get("since") or 0.0)
        if self._strata_since is not None and tot_since > 0.0 and tot_since != self._strata_since:
            self._strata_req_history.clear()
        if tot_since > 0.0:
            self._strata_since = tot_since

        clean_reqs = []
        for r in reqs[:40]:
            sid = r.get("id")
            t_start = float(r.get("time") or 0.0)
            dur_s = round(float(r.get("duration_s") or 0.0), 2)
            end_t = round(t_start + dur_s, 3)
            ro = int(r.get("drafts_offered") or 0)
            ra = int(r.get("drafts_accepted") or 0)
            p_ms = float(r.get("prompt_ms") or 0.0)
            raw_p_read = r.get("prompt_read")
            p_read = int(raw_p_read) if raw_p_read is not None else int(r.get("prompt_tokens") or 0)
            item = {
                "id": sid,
                "time": t_start,
                "end_time": end_t,
                "duration_s": dur_s,
                "finish": r.get("finish") or "",
                "prompt_tokens": int(r.get("prompt_tokens") or 0),
                "reused": int(r.get("reused") or 0),
                "reuse_pct": round(int(r.get("reused") or 0) / int(r.get("prompt_tokens") or 1) * 100.0, 1) if int(r.get("prompt_tokens") or 0) > 0 else 0.0,
                "output_tokens": int(r.get("output_tokens") or 0),
                "first_token_s": round(float(r.get("first_engine_token_s") or 0.0), 3),
                "prompt_ms": round(p_ms, 1),
                "prefill_tok_s": round(p_read / (p_ms / 1000.0), 1) if p_ms > 0 and p_read > 0 else 0.0,
                "decode_ms": round(float(r.get("decode_ms") or 0.0), 1),
                "decode_tok_s": round(float(r.get("decode_tok_s") or 0.0), 1),
                "hit_rate_pct": (100.0 if (float(r.get("hit_rate") or 0.0) == 0.0 and _exp_slots > 0 and _exp_total > 0 and _exp_slots >= _exp_total) else round(float(r.get("hit_rate") or 0.0) * 100.0, 1)),
                "ram_blobs": int(r.get("ram_blobs") or 0),
                "file_blobs": int(r.get("file_blobs") or 0),
                "draft_accept_pct": round((ra / ro) * 100.0, 1) if ro > 0 else None,
                "drafts_accepted": ra,
                "drafts_offered": ro,
                "reasoning_recoveries": int(r.get("reasoning_recoveries") or 0),
                "reasoning_repeat_coverage": r.get("reasoning_repeat_coverage"),
            }
            if sid:
                self._strata_req_history[sid] = item
            else:
                clean_reqs.append(item)

        if self._strata_req_history:
            ordered_hist = sorted(
                self._strata_req_history.values(),
                key=lambda x: (x["end_time"], x["time"]),
                reverse=True,
            )[:80]
            self._strata_req_history = OrderedDict((it["id"], it) for it in ordered_hist)
            clean_reqs.extend(ordered_hist)

        clean_reqs.sort(key=lambda x: (x["end_time"], x["time"]), reverse=True)
        clean_reqs = clean_reqs[:60]

        return {
            "online": bool(ok_h and (health or {}).get("loaded", True)),
            "latency_ms": lat_m,
            "error": None,
            "health": health or {},
            "engine": {
                "model": eng.get("model") or (health or {}).get("model", ""),
                "version": eng.get("version") or eng.get("engine", ""),
                "max_context": eng.get("max_context") or eng.get("context", 0),
                "images": bool(eng.get("images", False)),
                "kv": eng.get("kv", ""),
                "kv_resident": eng.get("kv_resident", 0),
                "expert_slots": eng.get("expert_slots", 0),
                "experts": eng.get("experts", 0),
                "expert_cache_mib": eng.get("expert_cache_mib", 0),
                "expert_slots_primary": eng.get("expert_slots_primary", 0),
                "expert_cache_primary_mib": eng.get("expert_cache_primary_mib", 0),
                "arena_mib": eng.get("arena_mib", 0),
                "vram_free_mib": eng.get("vram_free_mib", 0),
                "drafting": eng.get("drafting", ""),
                "spec": eng.get("spec", 0),
                "mtp_max": eng.get("mtp_max", 0),
                "lookup": eng.get("lookup", 0),
                "spec_min_p": eng.get("spec_min_p", ""),
                "prefill_stages": eng.get("prefill_stages", 0),
                "prefill_cap": eng.get("prefill_cap", 0),
                "pool_workers": eng.get("pool_workers", 0),
                "batch_groups": int(eng.get("batch_groups") or 0),
                "drafting_note": eng.get("drafting_note", ""),
            },
            "live": {
                "state": live.get("state") or "idle",
                "queued": int(live.get("queued") or 0),
                "phase": live.get("phase"),
                "prompt_tokens": live.get("prompt_tokens"),
                "prompt_read": live.get("prompt_read"),
                "prompt_total": live.get("prompt_total"),
                "generated": live.get("generated"),
                "max_tokens": live.get("max_tokens"),
                "elapsed_s": live.get("elapsed_s"),
                "tok_s": live.get("tok_s"),
                "tok_s_mean": live.get("tok_s_mean"),
                "prefill_tok_s_mean": live.get("prefill_tok_s_mean"),
                "reused": live.get("reused"),
                "parallel": int(live.get("parallel") or work.get("slots_effective") or 1),
                "running": int(live.get("running") or 0),
                "outside_slots": int(live.get("outside_slots") or work.get("outside_slots") or 0),
                "waiting": int(live.get("waiting") or work.get("waiting") or 0),
                "slots": live.get("slots") or [],
            },
            "work": {
                "slots_effective": int(work.get("slots_effective") or live.get("parallel") or 1),
                "active": int(work.get("active") or 0),
                "occupied_slots": int(work.get("occupied_slots") or 0),
                "outside_slots": int(work.get("outside_slots") or 0),
                "queued": int(work.get("queued") or 0),
                "waiting": int(work.get("waiting") or 0),
                "max_queue": work.get("max_queue"),
                "queue_timeout_s": work.get("queue_timeout_s"),
                "queue_timeouts": int(work.get("queue_timeouts") or 0),
                "oldest_queue_s": round(float(work.get("oldest_queue_s") or 0.0), 1),
                "slots": work.get("slots") or live.get("slots") or [],
                "requests": work.get("requests") or [],
            },
            "conversation_cache": {
                "enabled": bool(cc.get("enabled", False)),
                "budget_mib": int(cc.get("budget_mib") or 0),
                "slots": int(cc.get("slots") or 0),
                "parked": int(cc.get("parked") or 0),
                "used_mib": round(float(cc.get("bytes") or 0) / 1048576.0, 1),
                "parks": int(cc.get("parks") or 0),
                "restores": int(cc.get("restores") or 0),
                "evictions": int(cc.get("evictions") or 0),
                "requests": int(cc.get("requests") or 0),
                "requests_reused": int(cc.get("requests_reused") or 0),
                "reused_tokens": int(cc.get("reused_tokens") or 0),
                "prompt_tokens": int(cc.get("prompt_tokens") or 0),
                "short_slots": int(eng.get("conversation_cache_short_slots") or 0),
                "min_tokens": int(eng.get("conversation_cache_min_tokens") or 0),
                "long_tokens": int(eng.get("conversation_cache_long_tokens") or 0),
                "short_ttl_s": int(eng.get("conversation_cache_short_ttl_s") or 0),
                "refused": cc.get("refused") or {},
            },
            "totals": {
                "since": float(tot.get("since") or 0.0),
                "requests": int(tot.get("requests") or 0),
                "prompt_tokens": in_tok,
                "output_tokens": out_tok,
                "reused": reused_tok,
                "avg_decode_tok_s": avg_decode_tps,
                "avg_prefill_tok_s": avg_prefill_tps,
                "draft_accept_pct": draft_accept_pct,
                "drafts_accepted": d_acc,
                "drafts_offered": d_off,
                "avg_hit_pct": avg_hit_pct,
            },
            "requests": clean_reqs,
        }

    def _collect_newapi(self, strata_reqs):
        ok_s, _, lat_s, status_json, err_s = _http_get_json(f"{NEWAPI_BASE}/api/status", timeout=2.0)
        now = int(time.time())
        ts_24h = now - 86400
        ts_1h = now - 3600

        res = {
            "online": ok_s,
            "latency_ms": lat_s,
            "version": (status_json or {}).get("data", {}).get("version", "") if isinstance(status_json, dict) else "",
            "error": err_s if not ok_s else None,
            "summary": {
                "total_requests": 0,
                "requests_24h": 0,
                "requests_1h": 0,
                "prompt_tokens_total": 0,
                "input_tokens_total": 0,
                "cache_read_tokens_total": 0,
                "cache_write_tokens_total": 0,
                "completion_tokens_total": 0,
                "prompt_tokens_24h": 0,
                "input_tokens_24h": 0,
                "cache_read_tokens_24h": 0,
                "cache_write_tokens_24h": 0,
                "completion_tokens_24h": 0,
                "errors_24h": 0,
                "avg_frt_ms_24h": None,
                "avg_use_time_s_24h": None,
            },
            "channels": [],
            "tokens": [],
            "hourly_24h": [],
            "recent_logs": [],
        }

        if not os.path.exists(NEWAPI_DB):
            res["error"] = f"DB not found: {NEWAPI_DB}"
            return res

        con = None
        try:
            con = sqlite3.connect(f"file:{NEWAPI_DB}?mode=ro", uri=True, timeout=2.0)
            cur = con.cursor()

            # Channels (strict allowlist: no key/config!)
            for cid, name, status, resp_time in cur.execute(
                "SELECT id, name, status, response_time FROM channels ORDER BY id ASC"
            ).fetchall():
                res["channels"].append({
                    "id": cid,
                    "name": name or f"ch-{cid}",
                    "status": int(status or 0),
                    "response_time_ms": int(resp_time or 0),
                })

            # Registered tokens (strict allowlist: NEVER select key!)
            token_meta = {}
            for tid, tname, tstatus in cur.execute(
                "SELECT id, name, status FROM tokens ORDER BY id ASC"
            ).fetchall():
                key = tname or f"token-{tid}"
                token_meta[key] = {
                    "name": key,
                    "status": int(tstatus or 0),
                    "requests_total": 0,
                    "requests_24h": 0,
                    "prompt_tokens": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "completion_tokens": 0,
                    "errors_24h": 0,
                    "frt_sum": 0.0,
                    "frt_cnt": 0,
                    "last_seen": 0,
                }

            # All-time totals + per-token 4-way rollup (cached by MAX(id), COUNT(*) to keep steady-state ~0.1ms)
            sig = cur.execute("SELECT COALESCE(MAX(id), 0), COUNT(*) FROM logs WHERE type=2").fetchone()
            alltime_key = (int(sig[0] or 0), int(sig[1] or 0))
            if self._newapi_alltime_key != alltime_key or self._newapi_alltime_cache is None:
                per_tok_rows = cur.execute(
                    "SELECT COALESCE(NULLIF(token_name,''), username, 'unknown') AS tn, "
                    "COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
                    "COALESCE(SUM(CASE WHEN json_valid(other) THEN MAX(0, MIN(prompt_tokens, COALESCE(CAST(json_extract(other, '$.cache_tokens') AS INTEGER), 0))) ELSE 0 END), 0), "
                    "COALESCE(SUM(CASE WHEN json_valid(other) THEN MAX(0, MIN(MAX(0, prompt_tokens - MAX(0, MIN(prompt_tokens, COALESCE(CAST(json_extract(other, '$.cache_tokens') AS INTEGER), 0)))), COALESCE(CAST(json_extract(other, '$.cache_creation_tokens') AS INTEGER), 0))) ELSE 0 END), 0), "
                    "COALESCE(SUM(completion_tokens), 0), MAX(created_at) "
                    "FROM logs WHERE type=2 GROUP BY tn"
                ).fetchall()
                tot_req = tot_p = tot_cr = tot_cw = tot_c = 0
                cached_per_tok = []
                for tname, cnt, ptok, cr_tok, cw_tok, ctok, last_ts in per_tok_rows:
                    cnt_i = int(cnt or 0)
                    p_i = int(ptok or 0)
                    cr_i = min(p_i, max(0, int(cr_tok or 0)))
                    cw_i = min(max(0, p_i - cr_i), max(0, int(cw_tok or 0)))
                    in_i = max(0, p_i - cr_i - cw_i)
                    c_i = int(ctok or 0)
                    tot_req += cnt_i
                    tot_p += p_i
                    tot_cr += cr_i
                    tot_cw += cw_i
                    tot_c += c_i
                    cached_per_tok.append((tname, cnt_i, p_i, in_i, cr_i, cw_i, c_i, int(last_ts or 0)))
                self._newapi_alltime_cache = {
                    "total_requests": tot_req,
                    "prompt_tokens_total": tot_p,
                    "input_tokens_total": max(0, tot_p - tot_cr - tot_cw),
                    "cache_read_tokens_total": tot_cr,
                    "cache_write_tokens_total": tot_cw,
                    "completion_tokens_total": tot_c,
                    "per_tok": cached_per_tok,
                }
                self._newapi_alltime_key = alltime_key

            at = self._newapi_alltime_cache
            res["summary"]["total_requests"] = at["total_requests"]
            res["summary"]["prompt_tokens_total"] = at["prompt_tokens_total"]
            res["summary"]["input_tokens_total"] = at["input_tokens_total"]
            res["summary"]["cache_read_tokens_total"] = at["cache_read_tokens_total"]
            res["summary"]["cache_write_tokens_total"] = at["cache_write_tokens_total"]
            res["summary"]["completion_tokens_total"] = at["completion_tokens_total"]

            for tname, cnt_i, p_i, in_i, cr_i, cw_i, c_i, last_i in at["per_tok"]:
                entry = token_meta.setdefault(tname, {
                    "name": tname,
                    "status": 1,
                    "requests_total": 0,
                    "requests_24h": 0,
                    "prompt_tokens": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "completion_tokens": 0,
                    "errors_24h": 0,
                    "frt_sum": 0.0,
                    "frt_cnt": 0,
                    "last_seen": 0,
                })
                entry["requests_total"] = cnt_i
                entry["prompt_tokens"] = p_i
                entry["input_tokens"] = in_i
                entry["cache_read_tokens"] = cr_i
                entry["cache_write_tokens"] = cw_i
                entry["completion_tokens"] = c_i
                entry["last_seen"] = last_i

            # Last 24h logs for hourly chart + FRT/error metrics
            now_dt = datetime.fromtimestamp(now, tz=CST).replace(minute=0, second=0, microsecond=0)
            buckets = {}
            bucket_keys = []
            for h in range(23, -1, -1):
                dt = now_dt - timedelta(hours=h)
                bkey = int(dt.timestamp())
                bucket_keys.append(bkey)
                buckets[bkey] = {
                    "ts": bkey,
                    "label": dt.strftime("%H:00"),
                    "requests": 0,
                    "prompt_tokens": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "completion_tokens": 0,
                    "errors": 0,
                }

            frt_sum_24h = 0.0
            frt_cnt_24h = 0
            use_sum_24h = 0.0
            cnt_24h = 0
            cnt_1h = 0
            err_24h = 0
            ptok_24h = 0
            in_24h = 0
            cr_24h = 0
            cw_24h = 0
            ctok_24h = 0

            rows_24h = cur.execute(
                "SELECT created_at, COALESCE(NULLIF(token_name,''), username, 'unknown'), "
                "prompt_tokens, completion_tokens, use_time, other "
                "FROM logs WHERE type=2 AND created_at >= ? ORDER BY created_at ASC",
                (ts_24h,),
            ).fetchall()

            for c_at, tname, ptok, ctok, utime, other_raw in rows_24h:
                c_at = int(c_at or 0)
                ptok = int(ptok or 0)
                ctok = int(ctok or 0)
                utime = float(utime or 0.0)
                cr_raw, cw_raw = self._parse_log_cache_tokens(other_raw)
                cr_tok = min(ptok, max(0, cr_raw))
                cw_tok = min(max(0, ptok - cr_tok), max(0, cw_raw))
                in_tok = max(0, ptok - cr_tok - cw_tok)
                cnt_24h += 1
                if c_at >= ts_1h:
                    cnt_1h += 1
                ptok_24h += ptok
                in_24h += in_tok
                cr_24h += cr_tok
                cw_24h += cw_tok
                ctok_24h += ctok
                use_sum_24h += utime

                frt_ms, is_err, _ = self._parse_log_other(other_raw)
                if is_err:
                    err_24h += 1
                if frt_ms is not None and frt_ms > 0:
                    frt_sum_24h += frt_ms
                    frt_cnt_24h += 1

                # Hourly bucket
                h_ts = int(datetime.fromtimestamp(c_at, tz=CST).replace(minute=0, second=0, microsecond=0).timestamp())
                if h_ts in buckets:
                    b = buckets[h_ts]
                    b["requests"] += 1
                    b["prompt_tokens"] += ptok
                    b["input_tokens"] += in_tok
                    b["cache_read_tokens"] += cr_tok
                    b["cache_write_tokens"] += cw_tok
                    b["completion_tokens"] += ctok
                    if is_err:
                        b["errors"] += 1

                if tname in token_meta:
                    tm = token_meta[tname]
                    tm["requests_24h"] += 1
                    if is_err:
                        tm["errors_24h"] += 1
                    if frt_ms is not None and frt_ms > 0:
                        tm["frt_sum"] += frt_ms
                        tm["frt_cnt"] += 1

            res["summary"]["requests_24h"] = cnt_24h
            res["summary"]["requests_1h"] = cnt_1h
            res["summary"]["prompt_tokens_24h"] = ptok_24h
            res["summary"]["input_tokens_24h"] = in_24h
            res["summary"]["cache_read_tokens_24h"] = cr_24h
            res["summary"]["cache_write_tokens_24h"] = cw_24h
            res["summary"]["completion_tokens_24h"] = ctok_24h
            res["summary"]["errors_24h"] = err_24h
            res["summary"]["avg_frt_ms_24h"] = round(frt_sum_24h / frt_cnt_24h, 0) if frt_cnt_24h > 0 else None
            res["summary"]["avg_use_time_s_24h"] = round(use_sum_24h / cnt_24h, 2) if cnt_24h > 0 else None
            res["hourly_24h"] = [buckets[k] for k in bucket_keys]

            # Finalize per-token list sorted by last_seen desc, requests_total desc
            tokens_list = []
            for tm in token_meta.values():
                avg_frt = round(tm["frt_sum"] / tm["frt_cnt"], 0) if tm["frt_cnt"] > 0 else None
                tokens_list.append({
                    "name": tm["name"],
                    "status": tm["status"],
                    "requests_total": tm["requests_total"],
                    "requests_24h": tm["requests_24h"],
                    "prompt_tokens": tm["prompt_tokens"],
                    "input_tokens": tm["input_tokens"],
                    "cache_read_tokens": tm["cache_read_tokens"],
                    "cache_write_tokens": tm["cache_write_tokens"],
                    "completion_tokens": tm["completion_tokens"],
                    "errors_24h": tm["errors_24h"],
                    "avg_frt_ms": avg_frt,
                    "last_seen": tm["last_seen"],
                })
            tokens_list.sort(key=lambda x: (x["last_seen"], x["requests_total"]), reverse=True)
            res["tokens"] = tokens_list

            # Recent 60 logs + correlate with Strata requests
            raw_recent = cur.execute(
                "SELECT id, created_at, COALESCE(NULLIF(token_name,''), username, 'unknown'), "
                "model_name, prompt_tokens, completion_tokens, use_time, is_stream, channel_name, other "
                "FROM logs WHERE type=2 ORDER BY id DESC LIMIT 60"
            ).fetchall()

            parsed_rows = []
            for row in raw_recent:
                lid, c_at, tname, model, ptok, ctok, utime, is_stream, ch_name, other_raw = row
                c_at = int(c_at or 0)
                ptok = int(ptok or 0)
                ctok = int(ctok or 0)
                utime_i = int(utime or 0)
                frt_ms, is_err, err_reason = self._parse_log_other(other_raw)
                parsed_rows.append({
                    "id": lid,
                    "created_at": c_at,
                    "token_name": tname,
                    "model_name": model or "",
                    "prompt_tokens": ptok,
                    "completion_tokens": ctok,
                    "use_time_s": utime_i,
                    "is_stream": bool(is_stream),
                    "channel_name": ch_name or "",
                    "frt_ms": frt_ms,
                    "status": "error" if is_err else "ok",
                    "error_reason": err_reason,
                    "strata": None,
                })

            matched_by_idx = self._correlate_strata_reqs(parsed_rows, strata_reqs)
            for idx, entry in enumerate(parsed_rows):
                matched = matched_by_idx.get(idx)
                if matched:
                    entry["strata"] = {
                        "id": matched["id"],
                        "start_time": matched["time"],
                        "end_time": matched.get("end_time", round(matched["time"] + matched["duration_s"], 3)),
                        "duration_s": matched["duration_s"],
                        "decode_tok_s": matched["decode_tok_s"],
                        "prefill_tok_s": matched["prefill_tok_s"],
                        "first_token_s": matched["first_token_s"],
                        "hit_rate_pct": matched["hit_rate_pct"],
                        "draft_accept_pct": matched["draft_accept_pct"],
                        "reused": matched["reused"],
                        "reuse_pct": matched.get("reuse_pct", 0.0),
                        "finish": matched["finish"],
                    }
                res["recent_logs"].append(entry)
        except Exception as exc:
            res["error"] = str(exc)
        finally:
            if con is not None:
                con.close()

        return res

    @staticmethod
    def _parse_log_cache_tokens(other_raw):
        if not other_raw:
            return 0, 0
        try:
            obj = json.loads(other_raw)
        except Exception:
            return 0, 0
        if not isinstance(obj, dict):
            return 0, 0
        try:
            cr = int(obj.get("cache_tokens") or 0)
        except (TypeError, ValueError):
            cr = 0
        try:
            cw = int(obj.get("cache_creation_tokens") or 0)
        except (TypeError, ValueError):
            cw = 0
        return max(0, cr), max(0, cw)

    @staticmethod
    def _parse_log_other(other_raw):
        if not other_raw:
            return None, False, ""
        try:
            obj = json.loads(other_raw)
        except Exception:
            return None, False, ""
        if not isinstance(obj, dict):
            return None, False, ""
        frt = obj.get("frt")
        frt_ms = round(float(frt), 0) if isinstance(frt, (int, float)) and not isinstance(frt, bool) and frt > 0 else None
        ss = obj.get("stream_status")
        is_err = False
        err_reason = ""
        if isinstance(ss, dict) and ss.get("status") == "error":
            is_err = True
            err_reason = str(ss.get("end_reason") or ss.get("end_error") or "stream_error")[:60]
        return frt_ms, is_err, err_reason

    @staticmethod
    def _correlate_strata_reqs(log_entries, strata_reqs):
        """Match New API completion logs to Strata engine requests without start-time drift."""
        candidates = []
        for idx, entry in enumerate(log_entries):
            c_at = entry["created_at"]
            ptok = entry["prompt_tokens"]
            ctok = entry["completion_tokens"]
            utime = entry["use_time_s"]
            is_err = entry["status"] == "error"
            for sr in strata_reqs:
                sid = sr.get("id")
                if not sid:
                    continue
                sr_end = sr.get("end_time")
                if sr_end is None:
                    sr_end = sr["time"] + sr["duration_s"]
                dt = abs(c_at - sr_end)
                sr_ptok = sr["prompt_tokens"]
                sr_out = sr["output_tokens"]
                p_diff = abs(ptok - sr_ptok)
                c_diff = abs(ctok - sr_out)
                dur_diff = abs(utime - sr["duration_s"])
                if p_diff == 0 and c_diff == 0:
                    if dt > 30.0:
                        continue
                    score = dt * 2.0 + dur_diff * 0.2
                else:
                    if dt > 12.0:
                        continue
                    p_tol = max(12, int(max(ptok, sr_ptok, 1) * 0.10))
                    if p_diff > p_tol:
                        continue
                    c_tol = max(12, int(max(ctok, sr_out, 1) * 0.20))
                    if not is_err and ctok > 0 and sr_out > 0 and c_diff > c_tol:
                        continue
                    score = 100.0 + dt * 4.0 + p_diff * 0.5 + c_diff * 0.35 + dur_diff * 0.2
                candidates.append((score, idx, sr))

        candidates.sort(key=lambda item: (item[0], item[1]))
        matched = {}
        used_ids = set()
        for _, idx, sr in candidates:
            sid = sr["id"]
            if idx in matched or sid in used_ids:
                continue
            matched[idx] = sr
            used_ids.add(sid)
        return matched

    def _collect_tailscale(self):
        now = time.monotonic()
        if now - self._last_ts_poll < 15.0 and self._ts_cache.get("self"):
            return self._ts_cache
        self._last_ts_poll = now
        try:
            out = subprocess.run(
                ["tailscale", "status", "--json"],
                capture_output=True,
                text=True,
                timeout=3.0,
            ).stdout
            js = json.loads(out)
            self_node = js.get("Self") or {}
            self_ips = self_node.get("TailscaleIPs") or []
            peers = []
            for p in (js.get("Peer") or {}).values():
                ips = p.get("TailscaleIPs") or []
                cur_addr = p.get("CurAddr") or ""
                peers.append({
                    "hostname": p.get("HostName") or "",
                    "ip": ips[0] if ips else "",
                    "os": p.get("OS") or "",
                    "online": bool(p.get("Online", False)),
                    "active": bool(p.get("Active", False)),
                    "relay": p.get("Relay") or "",
                    "direct": bool(cur_addr),
                    "rx_mb": round(float(p.get("RxBytes") or 0) / 1048576.0, 2),
                    "tx_mb": round(float(p.get("TxBytes") or 0) / 1048576.0, 2),
                })
            peers.sort(key=lambda x: (not x["online"], not x["active"], x["hostname"].lower()))
            self._ts_cache = {
                "online": js.get("BackendState") == "Running",
                "magic_dns_suffix": js.get("MagicDNSSuffix") or "",
                "self": {
                    "hostname": self_node.get("HostName") or "",
                    "dns_name": (self_node.get("DNSName") or "").rstrip("."),
                    "ip": self_ips[0] if self_ips else BIND_HOST,
                    "relay": self_node.get("Relay") or "",
                },
                "peers": peers,
                "error": None,
            }
        except Exception as exc:
            self._ts_cache["error"] = str(exc)
        return self._ts_cache

    def _collect_tap(self):
        default_maint = {
            "enabled": False,
            "mode": "off",
            "reason": "",
            "since": None,
            "allow_count": 0,
            "blocked_count": 0,
            "last_blocked_at": None,
        }
        ok, _, lat_ms, data, err = _http_get_json(f"{TAP_BASE}/inflight", timeout=1.5)
        if not ok or not isinstance(data, dict):
            return {
                "online": False,
                "latency_ms": lat_ms,
                "tokens_loaded": 0,
                "active_count": 0,
                "model_only_clients": 0,
                "inference_queue": {},
                "maintenance": default_maint,
                "timeouts": {},
                "inflight": [],
                "recent_done": [],
                "error": err,
            }
        raw_maint = data.get("maintenance") if isinstance(data.get("maintenance"), dict) else {}
        maint = {
            "enabled": bool(raw_maint.get("enabled", False)),
            "mode": str(raw_maint.get("mode") or ("maintenance" if raw_maint.get("enabled") else "off")),
            "reason": str(raw_maint.get("reason") or ""),
            "since": raw_maint.get("since"),
            "allow_count": int(raw_maint.get("allow_count") or 0),
            "blocked_count": int(raw_maint.get("blocked_count") or 0),
            "last_blocked_at": raw_maint.get("last_blocked_at"),
        }
        return {
            "online": True,
            "latency_ms": lat_ms,
            "tokens_loaded": int(data.get("tokens_loaded") or 0),
            "active_count": int(data.get("active_count") or 0),
            "model_only_clients": int(data.get("model_only_clients") or 0),
            "inference_queue": data.get("inference_queue") if isinstance(data.get("inference_queue"), dict) else {},
            "maintenance": maint,
            "timeouts": data.get("timeouts") if isinstance(data.get("timeouts"), dict) else {},
            "inflight": data.get("inflight") or [],
            "recent_done": data.get("recent_done") or [],
            "error": None,
        }

    @staticmethod
    def _build_live_queue(strata: dict, tap: dict, now: float) -> dict:
        live = strata.get("live") or {}
        work = strata.get("work") or {}
        parallel = int(work.get("slots_effective") or live.get("parallel") or 1)
        slots = work.get("slots") or live.get("slots") or []
        work_reqs = work.get("requests") or []
        req_by_id = {r.get("id"): r for r in work_reqs if r.get("id")}

        items = []
        idle_slots = []
        used_req_ids = set()

        # 1. Busy batch slots (Slot #0, Slot #1, ...)
        busy_slot_count = sum(1 for x in slots if (x.get("state") or "idle").lower() != "idle")
        for s in slots:
            st = (s.get("state") or "idle").lower()
            if st == "idle":
                idle_slots.append({
                    "slot": s.get("slot"),
                    "group": s.get("group"),
                    "held_tokens": int(s.get("held_tokens") or 0),
                })
                continue
            rid = s.get("request_id")
            wr = req_by_id.get(rid) or {}
            if rid:
                used_req_ids.add(rid)
            queued_at = wr.get("queued_at")
            admitted_at = wr.get("admitted_at")
            elapsed = s.get("elapsed_s")
            if elapsed is None and admitted_at:
                elapsed = round(max(0.0, now - float(admitted_at)), 1)
            q_wait = (
                round(max(0.0, float(admitted_at) - float(queued_at)), 1)
                if queued_at and admitted_at
                else None
            )
            raw_phase = s.get("phase") or wr.get("phase") or (live.get("phase") if busy_slot_count == 1 and st != "reading" else None) or ""
            tool_name = s.get("tool") or wr.get("tool") or None
            if not tool_name and isinstance(raw_phase, str) and raw_phase.lower().startswith("writing a tool call:"):
                tool_name = raw_phase.split(":", 1)[1].strip() or None
            think_budget = s.get("thinking_budget") or wr.get("thinking_budget") or None
            recoveries = int(s.get("reasoning_recoveries") or wr.get("reasoning_recoveries") or 0)
            items.append({
                "kind": "running",
                "lane": f"Slot #{s.get('slot', 0)}",
                "slot": s.get("slot"),
                "group": s.get("group"),
                "request_id": rid or "",
                "state": st,
                "phase": _format_model_phase(raw_phase, st, tool_name, is_batch=True),
                "model_phase": raw_phase,
                "tool": tool_name,
                "thinking_budget": think_budget,
                "reasoning_recoveries": recoveries,
                "prompt_tokens": s.get("prompt_tokens") or wr.get("prompt_tokens"),
                "prompt_total": s.get("prompt_total"),
                "prompt_read": s["prompt_read"] if s.get("prompt_read") is not None else wr.get("prompt_read"),
                "prefill_tok_s": s.get("prefill_tok_s"),
                "reused": None,
                "generated": int(s.get("generated") or 0),
                "max_tokens": s.get("max_tokens") or wr.get("max_tokens"),
                "elapsed_s": round(float(elapsed), 1) if elapsed is not None else 0.0,
                "queue_wait_s": q_wait,
                "avg_tok_s": s.get("tok_s"),
                "cur_tok_s": None,
                "_anchor_ts": float(queued_at or admitted_at or now),
            })

        # 2. Solo fast-path active request (STRATA_PW_WITH_BATCH=1: outside_slots > 0 or single running)
        live_state = (live.get("state") or "idle").lower()
        outside = int(work.get("outside_slots") or live.get("outside_slots") or 0)
        if live_state not in ("idle", "offline") and (outside > 0 or not items):
            solo_wr = None
            for r in work_reqs:
                rid = r.get("id")
                if rid and rid in used_req_ids:
                    continue
                if r.get("slot") is None and (r.get("state") or "").lower() not in ("queued", "waiting"):
                    solo_wr = r
                    break
            if solo_wr is None:
                for r in work_reqs:
                    rid = r.get("id")
                    if rid and rid not in used_req_ids and r.get("slot") is None:
                        solo_wr = r
                        break
            rid = (solo_wr or {}).get("id") or ""
            if rid:
                used_req_ids.add(rid)
            queued_at = (solo_wr or {}).get("queued_at")
            admitted_at = (solo_wr or {}).get("admitted_at")
            elapsed = live.get("elapsed_s")
            if elapsed is None and admitted_at:
                elapsed = round(max(0.0, now - float(admitted_at)), 1)
            q_wait = (
                round(max(0.0, float(admitted_at) - float(queued_at)), 1)
                if queued_at and admitted_at
                else None
            )
            avg_tps = live.get("tok_s_mean")
            if avg_tps is None and live.get("tok_s") is not None:
                avg_tps = live.get("tok_s")
            items.append({
                "kind": "running",
                "lane": "Solo" if parallel > 1 else "活跃",
                "slot": None,
                "group": None,
                "request_id": rid,
                "state": live_state,
                "phase": _format_model_phase(live.get("phase"), live_state, None, is_batch=False),
                "model_phase": live.get("phase") or "",
                "tool": (live.get("phase").split(":", 1)[1].strip() if isinstance(live.get("phase"), str) and live.get("phase").lower().startswith("writing a tool call:") else None),
                "thinking_budget": None,
                "reasoning_recoveries": 0,
                "prompt_tokens": live.get("prompt_tokens") or (solo_wr or {}).get("prompt_tokens"),
                "prompt_total": live.get("prompt_total"),
                "prompt_read": live.get("prompt_read"),
                "prefill_tok_s": live.get("prefill_tok_s_mean"),
                "reused": live.get("reused"),
                "generated": int(live.get("generated") or 0),
                "max_tokens": live.get("max_tokens"),
                "elapsed_s": round(float(elapsed), 1) if elapsed is not None else 0.0,
                "queue_wait_s": q_wait,
                "avg_tok_s": round(float(avg_tps), 1) if avg_tps is not None else None,
                "cur_tok_s": round(float(live["tok_s"]), 1) if live.get("tok_s") is not None else None,
                "_anchor_ts": float(queued_at or admitted_at or (now - float(elapsed or 0.0))),
            })

        # 3. Queued / waiting requests from Strata work.requests
        queued_rows = [r for r in work_reqs if (r.get("id") not in used_req_ids)]
        queued_rows.sort(key=lambda r: float(r.get("queued_at") or now))
        for q_idx, r in enumerate(queued_rows, 1):
            q_at = float(r.get("queued_at") or now)
            wait_s = round(max(0.0, now - q_at), 1)
            items.append({
                "kind": "queued",
                "lane": f"排队 #{q_idx}",
                "slot": None,
                "group": None,
                "request_id": r.get("id") or "",
                "state": (r.get("state") or "queued").lower(),
                "phase": "等待空闲槽位",
                "prompt_tokens": r.get("prompt_tokens"),
                "prompt_read": None,
                "reused": None,
                "generated": 0,
                "max_tokens": None,
                "elapsed_s": wait_s,
                "queue_wait_s": wait_s,
                "avg_tok_s": None,
                "cur_tok_s": None,
                "_anchor_ts": q_at,
            })

        # Match Strata arrival against gateway forwarding time, after any gateway wait.
        tap_waiting = []
        tap_active = []
        for tp in tap.get("inflight") or []:
            if tp.get("queue_state") == "waiting":
                tap_waiting.append(tp)
            else:
                tap_active.append(tp)
        tap_waiting.sort(key=lambda tp: (not tp.get("priority"), tp.get("started_at") or 0))
        tap_recent = [
            d for d in (tap.get("recent_done") or [])
            if d.get("forwarded_at", d.get("started_at")) is not None
            and (now - float(d.get("ended_at") or 0)) <= 3.0
        ]
        tap_pool = tap_active + tap_recent
        used_tap = set()
        matched_items = set()

        pairs = []
        for i, it in enumerate(items):
            t_anchor = it["_anchor_ts"]
            for j, tp in enumerate(tap_pool):
                tp_start = float(tp.get("forwarded_at") or tp.get("started_at") or 0.0)
                dt = abs(t_anchor - tp_start)
                if dt <= 15.0:
                    # Slight preference for currently active tap entries over recently finished ones
                    penalty = 0.0 if j < len(tap_active) else 2.5
                    pairs.append((dt + penalty, i, j))
        pairs.sort()
        for _, i, j in pairs:
            if i in matched_items or j in used_tap:
                continue
            matched_items.add(i)
            used_tap.add(j)
            tp = tap_pool[j]
            items[i]["user"] = tp.get("token_name") or "unknown"
            items[i]["user_source"] = "exact"
            items[i]["client_app"] = tp.get("client_app") or ""
            items[i]["client_ip"] = tp.get("client_ip") or ""
            items[i]["req_bytes"] = tp.get("req_bytes")

        # 1-to-1 fallback if Vision encode delayed Strata admission >15s
        unmatched_items = [i for i in range(len(items)) if i not in matched_items]
        unmatched_active_tap = [j for j in range(len(tap_active)) if j not in used_tap]
        if len(unmatched_items) == 1 and len(unmatched_active_tap) == 1:
            i, j = unmatched_items[0], unmatched_active_tap[0]
            tp = tap_active[j]
            if float(tp.get("forwarded_at") or tp.get("started_at") or 0.0) <= items[i]["_anchor_ts"] + 3.0:
                matched_items.add(i)
                used_tap.add(j)
                items[i]["user"] = tp.get("token_name") or "unknown"
                items[i]["user_source"] = "exact"
                items[i]["client_app"] = tp.get("client_app") or ""
                items[i]["client_ip"] = tp.get("client_ip") or ""
                items[i]["req_bytes"] = tp.get("req_bytes")

        for i, it in enumerate(items):
            it.pop("_anchor_ts", None)
            if i not in matched_items:
                it["user"] = "本机直连 (:8080)" if tap.get("online") else "—"
                it["user_source"] = "direct" if tap.get("online") else "unavailable"
                it["client_app"] = ""
                it["client_ip"] = ""

        # Show gateway waiters in dispatch order, then forwarded requests still entering Strata.
        for j, tp in enumerate(tap_waiting + tap_active):
            gateway_waiting = j < len(tap_waiting)
            if not gateway_waiting and j - len(tap_waiting) in used_tap:
                continue
            lane = "网关 / 预处理"
            if gateway_waiting:
                queue_label = "网关优先" if tp.get("priority") else "网关排队"
                lane = f"{queue_label} #{j + 1}"
            items.append({
                "kind": "queued" if gateway_waiting else "entering",
                "lane": lane,
                "slot": None,
                "group": None,
                "request_id": tp.get("id") or "",
                "user": tp.get("token_name") or "unknown",
                "user_source": "exact",
                "client_app": tp.get("client_app") or "",
                "client_ip": tp.get("client_ip") or "",
                "state": "queued" if gateway_waiting else "proxying",
                "phase": "等待推理空位" if gateway_waiting else "网关转发 / 视觉编码",
                "prompt_tokens": None,
                "prompt_read": None,
                "reused": None,
                "generated": 0,
                "max_tokens": None,
                "elapsed_s": float(tp.get("elapsed_s") or 0.0),
                "queue_wait_s": None,
                "avg_tok_s": None,
                "cur_tok_s": None,
                "req_bytes": tp.get("req_bytes"),
            })

        history = [row for row in (strata.get("requests") or []) if row["finish"] in ("stop", "length")]
        for item in items:
            item["progress"] = _task_progress(item, history)
        running_cnt = sum(1 for it in items if it["kind"] == "running")
        queued_cnt = sum(1 for it in items if it["kind"] == "queued")
        agg_tok_s = round(sum(float(it.get("cur_tok_s") or it.get("avg_tok_s") or 0.0) for it in items if it["kind"] == "running"), 1)
        return {
            "parallel": parallel,
            "running_count": running_cnt,
            "queued_count": queued_cnt,
            "entering_count": sum(1 for it in items if it["kind"] == "entering"),
            "max_queue": work.get("max_queue"),
            "queue_timeout_s": work.get("queue_timeout_s"),
            "queue_timeouts": int(work.get("queue_timeouts") or 0),
            "agg_live_tok_s": agg_tok_s,
            "tap_online": bool(tap.get("online")),
            "tap_tokens_loaded": int(tap.get("tokens_loaded") or 0),
            "idle_slots": idle_slots,
            "items": items,
        }

    def _assign_gpu_roles(self, gpus, eng: dict, online: bool):
        layout = self._read_active_route_layout(eng, online)
        kfd_mapped = layout is not None and len(gpus) >= 2 and all(g.get("hip_index") is not None for g in gpus)
        for g in gpus:
            eff_idx = g.get("hip_index") if kfd_mapped else None
            if layout is not None and eff_idx == layout["gpu_a"]:
                g["role"] = layout["stage0"]
            elif layout is not None and eff_idx == layout["gpu_b"]:
                g["role"] = layout["stage1"]
            else:
                g["role"] = f"{g.get('short_name') or 'GPU'} ({g.get('card', '?')})"
        return layout

    def poll_once(self, sample_interval):
        now = time.time()
        host = self._collect_host()
        gpus = self._collect_gpus()
        power = _machine_power(gpus)
        ENERGY_METER.update(power)
        # In ultra-fast (sub-0.5s) mode keep the network polls at 2Hz so the HTTP
        # server, strata and tap are not hammered at 20 requests per second.
        ultra_fast = sample_interval < FAST_POLL_INTERVAL - 1e-6
        poll_now = time.monotonic()
        refresh_net = (
            not ultra_fast
            or self._last_strata_poll is None
            or poll_now - self._last_strata_poll >= FAST_POLL_INTERVAL
        )
        if refresh_net:
            strata = self._collect_strata()
            self._strata_cache = strata
            self._last_strata_poll = poll_now
            tap = self._collect_tap()
            self._tap_cache = tap
            self._last_tap_poll = poll_now
        else:
            strata = self._strata_cache if self._strata_cache is not None else self._collect_strata()
            tap = self._tap_cache if self._tap_cache is not None else self._collect_tap()
        self._assign_gpu_roles(gpus, strata.get("engine") or {}, bool(strata.get("online")))
        live_queue = self._build_live_queue(strata, tap, now)
        # Smooth intra-chunk prefill progress between 5120-token PP updates at 0.5s polling
        now_m = time.monotonic()
        active_pp_keys = set()
        hist_ok = [row for row in (strata.get("requests") or []) if row.get("finish") in ("stop", "length")]
        avg_pf_fallback = float((strata.get("totals") or {}).get("avg_prefill_tok_s") or 2200.0)
        for it in (live_queue.get("items") or []):
            if it.get("kind") != "running" or it.get("state") not in ("reading", "prefill"):
                continue
            ptot = int(it.get("prompt_total") or it.get("prompt_tokens") or 0)
            if ptot <= 0:
                continue
            key = f"{it.get('lane')}:{it.get('request_id') or ptot}"
            active_pp_keys.add(key)
            raw_read = int(it.get("prompt_read") or 0)
            prev = self._pp_anchor.get(key)
            if prev is None or raw_read != prev[0]:
                self._pp_anchor[key] = (raw_read, now_m)
                est_read = raw_read
            else:
                dt = max(0.0, now_m - prev[1])
                rate = float(it.get("prefill_tok_s") or avg_pf_fallback or 2200.0)
                est_read = min(ptot - 1, raw_read + min(5120, int(dt * rate)))
            if est_read > raw_read:
                it["prompt_read"] = est_read
                it["progress"] = _task_progress(it, hist_ok)
                if it.get("progress"):
                    it["progress"]["estimated"] = True
        for stale_k in list(self._pp_anchor.keys()):
            if stale_k not in active_pp_keys:
                self._pp_anchor.pop(stale_k, None)
        sample_mono = time.monotonic()
        if (sample_interval >= POLL_INTERVAL or self._last_newapi_poll is None
                or sample_mono - self._last_newapi_poll >= POLL_INTERVAL):
            pool = list(self._strata_req_history.values()) if self._strata_req_history else (strata.get("requests") or [])
            self._newapi_cache = self._collect_newapi(pool)
            self._last_newapi_poll = sample_mono
        ts_mesh = self._collect_tailscale()

        live_obj = strata.get("live") or {}
        live_tok_s = max(float(live_obj.get("tok_s") or 0.0), float(live_queue.get("agg_live_tok_s") or 0.0))
        any_reading = (live_obj.get("state") in ("reading", "prefill")) or any(
            it.get("kind") == "running" and it.get("state") in ("reading", "prefill")
            for it in (live_queue.get("items") or [])
        )
        live_prefill_s = float(live_obj.get("prefill_tok_s_mean") or 0.0) if any_reading else 0.0

        point = {
            "t": round(now, 3),
            "sample_interval_s": sample_interval,
            "watts": power["watts_now"],
            "g0_busy": gpus[0]["busy_pct"] if len(gpus) > 0 else 0,
            "g1_busy": gpus[1]["busy_pct"] if len(gpus) > 1 else 0,
            "g0_temp": gpus[0]["temp_junc_c"] if len(gpus) > 0 else None,
            "g1_temp": gpus[1]["temp_junc_c"] if len(gpus) > 1 else None,
            "cpu_pct": host.get("cpu_pct") or 0.0,
            "ram_used_gib": host.get("ram_used_gib") or 0.0,
            "live_tok_s": round(live_tok_s, 1),
            "live_prefill_s": round(live_prefill_s, 1),
        }
        self._history.append(point)
        while self._history and self._history[0]["t"] < now - HISTORY_WINDOW_S:
            self._history.popleft()

        # Backfill short prefill bursts from completed Strata requests onto matching timeline slots
        # so 1-2s prefills between 2.5s polls are still faithfully visible on the 6m prefill chart.
        hist_list = [dict(p) for p in self._history]
        if hist_list and not ultra_fast:
            t_min = hist_list[0]["t"] - 3
            for sr in (strata.get("requests") or []):
                pf_tps = float(sr.get("prefill_tok_s") or 0.0)
                if pf_tps <= 0:
                    continue
                req_t = float(sr.get("time") or 0.0)
                req_pf_end = req_t + max(1.0, float(sr.get("prompt_ms") or 0.0) / 1000.0)
                if req_pf_end < t_min:
                    continue
                # Find closest sample(s) spanning the request's prefill window
                best_idx = None
                best_dt = 1e9
                for idx, hp in enumerate(hist_list):
                    margin = min(1.5, hp["sample_interval_s"] * 0.6)
                    if req_t - margin <= hp["t"] <= req_pf_end + margin:
                        hp["live_prefill_s"] = max(hp.get("live_prefill_s", 0.0), round(pf_tps, 1))
                        best_idx = -1
                    else:
                        dt = abs(hp["t"] - req_t)
                        if dt < best_dt:
                            best_dt = dt
                            best_idx = idx
                if best_idx is not None and best_idx >= 0 and best_dt <= 3.5:
                    hist_list[best_idx]["live_prefill_s"] = max(hist_list[best_idx].get("live_prefill_s", 0.0), round(pf_tps, 1))

        snap = {
            "ready": True,
            "ts": now,
            "ts_cst": datetime.fromtimestamp(now, tz=CST).strftime("%Y-%m-%d %H:%M:%S CST"),
            "monitor": {
                "bind": BIND_HOST,
                "port": BIND_PORT,
                "newapi_url": f"http://{BIND_HOST}:3000",
                "poll_interval_s": sample_interval,
            },
            "host": host,
            "gpus": gpus,
            "strata": strata,
            "tap": {
                "online": tap.get("online", False),
                "latency_ms": tap.get("latency_ms"),
                "tokens_loaded": tap.get("tokens_loaded", 0),
                "active_count": tap.get("active_count", 0),
                "model_only_clients": tap.get("model_only_clients", 0),
                "inference_queue": tap.get("inference_queue") or {},
                "maintenance": tap.get("maintenance") or {
                    "enabled": False,
                    "mode": "off",
                    "reason": "",
                    "since": None,
                    "allow_count": 0,
                    "blocked_count": 0,
                    "last_blocked_at": None,
                },
                "timeouts": tap.get("timeouts") or {},
                "error": tap.get("error"),
            },
            "live_queue": live_queue,
            "newapi": self._newapi_cache,
            "power": ENERGY_METER.snapshot(),
            "tailscale": ts_mesh,
            "history": hist_list,
        }
        raw_bytes = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_bytes, compresslevel=1 if ultra_fast else 6)
        with self._lock:
            self._snapshot = snap
            self._snapshot_bytes = raw_bytes
            self._snapshot_gz = gz_bytes

    def start(self):
        started = time.monotonic()
        self.poll_once(POLL_INTERVAL)
        self._poll_thread = threading.Thread(target=self._loop, args=(started,))
        self._poll_thread.start()

    def _loop(self, started):
        while not self._stop.is_set():
            self._poll_wakeup.clear()
            interval = self._sample_interval()
            wait = max(0.0, started + interval - time.monotonic())
            if self._poll_wakeup.wait(wait) or self._stop.is_set():
                continue
            started = time.monotonic()
            try:
                self.poll_once(self._sample_interval())
            except Exception as exc:
                sys.stderr.write(f"[x99-monitor] poll error: {exc}\n")
                sys.stderr.flush()

    def stop(self):
        self._stop.set()
        self._poll_wakeup.set()
        if self._poll_thread is not None:
            self._poll_thread.join()
        try:
            ENERGY_METER.save()
        except Exception:
            pass


COLLECTOR = TelemetryCollector()

MAX_CONNS_PER_IP = int(os.environ.get("MONITOR_MAX_CONNS_PER_IP", "2"))
SOCKET_IDLE_TIMEOUT_S = float(os.environ.get("MONITOR_SOCKET_TIMEOUT_S", "20.0"))


class SessionGuard:
    """Keep only the newest browser dashboard session per client IP.

    - A fresh page load sends `?cid=<id>&claim=1`, immediately taking ownership for that IP
      and shutting down older sockets belonging to superseded or legacy pre-patch tabs.
    - Superseded `cid`s receive HTTP 409 so the new frontend halts all timers cleanly.
    - Legacy pre-patch browser tabs (Mozilla UA without `cid`) receive tiny HTTP 410 responses
      instead of 6-53 KB snapshots and are evicted first when connections compete.
    - Non-browser CLI/API callers (or `?raw=1`) are unaffected.
    """

    def __init__(self, max_conns_per_ip: int = 2):
        self._lock = threading.Lock()
        self._max_conns = max(1, int(max_conns_per_ip))
        self._active_cid = {}          # ip -> cid
        self._evicted = {}             # ip -> deque[cid]
        self._conns = {}               # ip -> OrderedDict[sock, dict]

    @staticmethod
    def _close_sock(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def register_conn(self, ip: str, sock):
        to_close = []
        with self._lock:
            od = self._conns.setdefault(ip, OrderedDict())
            od[sock] = {"cid": None, "stale": False, "ts": time.monotonic()}
            to_close = self._trim_locked(ip, keep=sock)
        for s in to_close:
            self._close_sock(s)

    def unregister_conn(self, ip: str, sock):
        with self._lock:
            od = self._conns.get(ip)
            if od and sock in od:
                od.pop(sock, None)
                if not od:
                    self._conns.pop(ip, None)

    def _trim_locked(self, ip: str, keep=None):
        od = self._conns.get(ip)
        if not od or len(od) <= self._max_conns:
            return []
        active = self._active_cid.get(ip)
        evict = []
        # Priority 1: stale legacy browser sockets
        for s, meta in list(od.items()):
            if len(od) <= self._max_conns:
                break
            if s is keep:
                continue
            if meta.get("stale"):
                od.pop(s, None)
                evict.append(s)
        # Priority 2: sockets from superseded cids
        for s, meta in list(od.items()):
            if len(od) <= self._max_conns:
                break
            if s is keep:
                continue
            if active and meta.get("cid") and meta.get("cid") != active:
                od.pop(s, None)
                evict.append(s)
        # Priority 3: oldest sockets
        for s in list(od.keys()):
            if len(od) <= self._max_conns:
                break
            if s is keep:
                continue
            od.pop(s, None)
            evict.append(s)
        return evict

    def mark_stale(self, ip: str, sock) -> bool:
        """Mark sock as a legacy browser tab. Returns True if caller should close after replying."""
        to_close = []
        should_close = False
        with self._lock:
            od = self._conns.setdefault(ip, OrderedDict())
            od[sock] = {"cid": None, "stale": True, "ts": time.monotonic()}
            # Evict any OTHER stale sockets from this IP so legacy tabs can never stack
            for s, meta in list(od.items()):
                if s is not sock and meta.get("stale"):
                    od.pop(s, None)
                    to_close.append(s)
            # If an active modern session exists on this IP, don't let legacy hold a keep-alive slot
            if self._active_cid.get(ip) is not None or len(od) >= self._max_conns:
                should_close = True
        for s in to_close:
            self._close_sock(s)
        return should_close

    def evict_stale(self, ip: str, keep=None):
        to_close = []
        with self._lock:
            od = self._conns.get(ip)
            if od:
                for s, meta in list(od.items()):
                    if s is not keep and meta.get("stale"):
                        od.pop(s, None)
                        to_close.append(s)
        for s in to_close:
            self._close_sock(s)

    def check_or_claim(self, ip: str, cid: str, claim: bool, sock):
        """Return (allowed: bool, active_cid: str)."""
        to_close = []
        with self._lock:
            evicted_q = self._evicted.setdefault(ip, deque(maxlen=64))
            cur_active = self._active_cid.get(ip)
            od = self._conns.setdefault(ip, OrderedDict())

            if claim:
                if cid in evicted_q:
                    evicted_q = deque((x for x in evicted_q if x != cid), maxlen=64)
                    self._evicted[ip] = evicted_q
                if cur_active and cur_active != cid and cur_active not in evicted_q:
                    evicted_q.append(cur_active)
                self._active_cid[ip] = cid
                if sock in od:
                    od[sock]["cid"] = cid
                    od[sock]["stale"] = False
                else:
                    od[sock] = {"cid": cid, "stale": False, "ts": time.monotonic()}
                # Immediately evict all sockets from older sessions or legacy tabs on this IP
                for s, meta in list(od.items()):
                    if s is sock:
                        continue
                    if meta.get("stale") or (meta.get("cid") and meta.get("cid") != cid):
                        od.pop(s, None)
                        to_close.append(s)
                to_close.extend(self._trim_locked(ip, keep=sock))
                allowed, active_now = True, cid
            else:
                if cid in evicted_q:
                    allowed, active_now = False, cur_active or ""
                elif cur_active is None:
                    # Seamless adoption after server restart
                    self._active_cid[ip] = cid
                    if sock in od:
                        od[sock]["cid"] = cid
                        od[sock]["stale"] = False
                    allowed, active_now = True, cid
                elif cur_active == cid:
                    if sock in od:
                        od[sock]["cid"] = cid
                        od[sock]["stale"] = False
                    allowed, active_now = True, cur_active
                else:
                    if cid not in evicted_q:
                        evicted_q.append(cid)
                    allowed, active_now = False, cur_active

        for s in to_close:
            self._close_sock(s)
        return allowed, active_now

    def stats(self):
        with self._lock:
            return {
                "active_ips": len(self._active_cid),
                "open_conns": sum(len(od) for od in self._conns.values()),
            }


SESSION_GUARD = SessionGuard(max_conns_per_ip=MAX_CONNS_PER_IP)


class MonitorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(SOCKET_IDLE_TIMEOUT_S)
        except OSError:
            pass
        ip = self.client_address[0] if self.client_address else ""
        if ip:
            SESSION_GUARD.register_conn(ip, self.connection)

    def finish(self):
        ip = self.client_address[0] if self.client_address else ""
        try:
            super().finish()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            pass
        finally:
            if ip:
                SESSION_GUARD.unregister_conn(ip, self.connection)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True

    def log_message(self, fmt, *args):
        # Quiet normal polling access logs to avoid disk churn
        pass

    def _client_wants_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _is_browser_ua(self) -> bool:
        ua = (self.headers.get("User-Agent") or "").lower()
        return "mozilla/" in ua

    def _parse_qs(self):
        if "?" not in self.path:
            return {}
        return urllib.parse.parse_qs(self.path.split("?", 1)[1], keep_blank_values=False)

    def _check_session(self, qs: dict) -> bool:
        """Enforce single latest browser session per client IP. Returns True if request may proceed."""
        ip = self.client_address[0] if self.client_address else ""
        cid = (qs.get("cid") or [""])[0].strip()[:64]
        claim = (qs.get("claim") or [""])[0] == "1"
        raw = (qs.get("raw") or [""])[0] == "1"

        if not cid:
            if self._is_browser_ua() and not raw:
                should_close = SESSION_GUARD.mark_stale(ip, self.connection)
                self._send_bytes(
                    HTTPStatus.GONE,
                    "application/json; charset=utf-8",
                    b'{"error":"stale_tab","hint":"reload / or use ?raw=1"}',
                    close_conn=should_close,
                )
                return False
            # CLI / script / explicit ?raw=1: allow once without holding keep-alive slot
            self.close_connection = True
            return True

        allowed, _ = SESSION_GUARD.check_or_claim(ip, cid, claim, self.connection)
        if not allowed:
            self._send_bytes(
                HTTPStatus.CONFLICT,
                "application/json; charset=utf-8",
                '{"error":"superseded","message":"已在更新的浏览器窗口打开，当前页已暂停轮询"}'.encode("utf-8"),
                close_conn=True,
            )
            return False
        return True

    def _send_bytes(
        self,
        code: int,
        content_type: str,
        data: bytes,
        cache_control: str = "no-store",
        is_gzip: bool = False,
        auto_gzip: bool = False,
        close_conn: bool = False,
    ):
        if auto_gzip and not is_gzip and len(data) >= 512 and self._client_wants_gzip():
            data = gzip.compress(data, compresslevel=6)
            is_gzip = True
        if close_conn:
            self.close_connection = True
        sending_close = bool(close_conn or self.close_connection)
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            if is_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            if sending_close:
                self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        qs = self._parse_qs()
        want_gz = self._client_wants_gzip()
        ip = self.client_address[0] if self.client_address else ""
        if path in ("/", "/index.html"):
            if ip:
                SESSION_GUARD.evict_stale(ip, keep=self.connection)
            body, is_gz = COLLECTOR.get_index_payload(want_gz)
            if not body:
                self._send_bytes(HTTPStatus.INTERNAL_SERVER_ERROR, "text/plain; charset=utf-8", b"index.html missing")
                return
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", body, cache_control="no-cache", is_gzip=is_gz)
        elif path == "/api/snapshot":
            if not self._check_session(qs):
                return
            sample_ms = (qs.get("sample") or [""])[0].strip()
            if sample_ms.isdigit():
                ms = int(sample_ms)
                if 50 <= ms <= 2500:
                    COLLECTOR.request_fast_samples(ms / 1000.0)
            body, is_gz = COLLECTOR.get_snapshot_payload(want_gz)
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body, is_gzip=is_gz)
        elif path == "/api/power":
            if not self._check_session(qs):
                return
            rng = "1h"
            if qs.get("range"):
                rng = qs["range"][0].strip() or "1h"
            body = json.dumps(ENERGY_METER.series(rng), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body, auto_gzip=True)
        elif path == "/api/health":
            payload = json.dumps({"status": "ok", "ts": time.time(), "sessions": SESSION_GUARD.stats()}).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", payload, close_conn=True)
        else:
            self._send_bytes(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not_found"}')


    def do_HEAD(self):
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/", "/index.html", "/api/health", "/api/snapshot", "/api/power"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.send_header("Content-Length", "0")
                self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            self.close_connection = True


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def wait_for_bind_address(host: str, port: int, max_wait_s: int = 30):
    deadline = time.monotonic() + max_wait_s
    last_err = None
    while time.monotonic() < deadline:
        try:
            srv = ReusableThreadingHTTPServer((host, port), MonitorHandler)
            return srv
        except OSError as exc:
            last_err = exc
            time.sleep(1.0)
    raise RuntimeError(f"Failed to bind {host}:{port} after {max_wait_s}s: {last_err}")


def main():
    server = wait_for_bind_address(BIND_HOST, BIND_PORT)
    sys.stderr.write(f"[x99-monitor] listening strictly on http://{BIND_HOST}:{BIND_PORT}\n")
    sys.stderr.flush()

    def _shutdown(signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        COLLECTOR.start()
        server.serve_forever(poll_interval=0.5)
    finally:
        COLLECTOR.stop()
        server.server_close()


if __name__ == "__main__":
    main()
