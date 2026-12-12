#!/usr/bin/env python3
"""End-to-end production acceptance verifier for Qwen4-35B-A3B (x99-p18-q4lite-v2.2 + CPU AVX2 Vision).
Verifies :8080 (Strata), :3000 (x99-api-tap -> new-api :3001), :8090 (x99-monitor),
end-to-end multimodal vision (64x64 red PNG + 800x480 real photo), hardware guardrails,
and intact QFN rollback invariants.
"""
from __future__ import annotations

import base64
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import urllib.request
import zlib

DATA = Path(os.environ.get("DATA_DIR", str(Path.home() / "strata-data")))
QFN_REL = DATA / "releases/x99-p18-v1.0"
QFN_TABLE = DATA / "tuning/gfx906-rocblas-5.5.0.cd957402309.txt"
QFN_TABLE_SHA = "9c386e978f931f9c06c519793506daa75034d7ca0977e164e5aeb40465f8c76f"
MODEL = "qwen4-35b-a3b"


def http_json(url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 120.0):
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data else "GET")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw), time.monotonic() - t0


def make_red64_png() -> bytes:
    w, h = 64, 64
    raw = b"".join(b"\x00" + bytes((230, 20, 20)) * w for _ in range(h))
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def sha256_file(p: Path) -> str:
    with p.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def read_gpu_stats() -> list[dict]:
    out = []
    for cdir in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        hw_list = sorted((cdir / "device/hwmon").glob("hwmon*")) if (cdir / "device/hwmon").exists() else []
        vram_u = cdir / "device/mem_info_vram_used"
        vram_t = cdir / "device/mem_info_vram_total"
        if not hw_list or not vram_u.exists():
            continue
        hw = hw_list[0]
        rec = {
            "card": cdir.name,
            "vram_used_mib": int(vram_u.read_text().strip()) // 1048576,
            "vram_total_mib": int(vram_t.read_text().strip()) // 1048576,
        }
        for name, fn, div in [("junc_c", "temp2_input", 1000), ("power_cap_w", "power1_cap", 1000000), ("pwm1", "pwm1", 1)]:
            fp = hw / fn
            if fp.exists():
                rec[name] = int(fp.read_text().strip()) // div
        out.append(rec)
    return out


def read_meminfo() -> dict:
    want = {}
    for ln in Path("/proc/meminfo").read_text().splitlines():
        for k in ("MemAvailable", "Mlocked", "SwapTotal", "SwapFree"):
            if ln.startswith(k + ":"):
                want[k] = int(ln.split()[1]) // 1024  # MiB
    return want


def main() -> int:
    api_key = sys.argv[1] if len(sys.argv) > 1 else ""
    report: dict = {"checks": {}}

    # 1. Strata :8080 health & models
    st, health, dt = http_json("http://127.0.0.1:8080/health", timeout=10)
    assert st == 200 and health.get("status") == "ok" and health.get("loaded") is True, f"Bad health: {health}"
    assert health.get("model") == MODEL, f"Unexpected model: {health}"
    assert health.get("images") is True, f"Vision not active: {health}"
    assert health.get("max_context") == 524288, f"Unexpected max_context: {health}"
    report["checks"]["health_8080"] = {"ok": True, "health": health}
    print(f"[1/7] :8080/health OK: {json.dumps(health)}")

    # 2. Direct :8080 short text chat
    st, r_txt, dt_txt = http_json(
        "http://127.0.0.1:8080/v1/chat/completions",
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "temperature": 0,
            "max_tokens": 16,
            "reasoning_effort": "none",
        },
        timeout=60,
    )
    ans = r_txt["choices"][0]["message"]["content"].strip()
    assert "OK" in ans, f"Bad short chat reply: {ans!r}"
    report["checks"]["direct_chat"] = {"ok": True, "wall_s": round(dt_txt, 2), "reply": ans}
    print(f"[2/7] Direct :8080 chat OK ({dt_txt:.2f}s): {ans!r}")

    # 3. Direct :8080 vision 64x64 red PNG
    vram_before = read_gpu_stats()
    b64_red = base64.b64encode(make_red64_png()).decode("ascii")
    st, r_v1, dt_v1 = http_json(
        "http://127.0.0.1:8080/v1/chat/completions",
        {
            "model": MODEL,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_red}"}},
                    {"type": "text", "text": "What single color is this image? Reply with one English word only."},
                ],
            }],
            "temperature": 0,
            "max_tokens": 16,
            "reasoning_effort": "none",
        },
        timeout=90,
    )
    ans_v1 = r_v1["choices"][0]["message"]["content"].strip()
    assert "red" in ans_v1.lower(), f"Bad 64x64 red vision reply: {ans_v1!r}"
    vram_after1 = read_gpu_stats()
    report["checks"]["vision_red64"] = {"ok": True, "wall_s": round(dt_v1, 2), "reply": ans_v1}
    print(f"[3/7] Direct :8080 vision 64x64 OK ({dt_v1:.2f}s): {ans_v1!r}")

    # 4. Direct :8080 vision 800x480 real image (if present)
    img800 = DATA / "vision-test-800.png"
    if img800.exists():
        b64_800 = base64.b64encode(img800.read_bytes()).decode("ascii")
        st, r_v2, dt_v2 = http_json(
            "http://127.0.0.1:8080/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_800}"}},
                        {"type": "text", "text": "用一句话简要描述这张图的主要内容。"},
                    ],
                }],
                "temperature": 0,
                "max_tokens": 64,
                "reasoning_effort": "none",
            },
            timeout=120,
        )
        ans_v2 = r_v2["choices"][0]["message"]["content"].strip()
        assert len(ans_v2) >= 4, f"Empty 800x480 vision reply: {ans_v2!r}"
        report["checks"]["vision_800x480"] = {"ok": True, "wall_s": round(dt_v2, 2), "reply": ans_v2[:120]}
        print(f"[4/7] Direct :8080 vision 800x480 OK ({dt_v2:.2f}s): {ans_v2[:80]!r}")
    else:
        print("[4/7] SKIP 800x480 (file not found)")

    # 5. Gateway :3000 (x99-api-tap -> new-api :3001) + :8090 monitor
    st_na, na_status, _ = http_json("http://127.0.0.1:3000/api/status", timeout=10)
    assert st_na == 200 and na_status.get("success") is True, f"Bad :3000/api/status: {na_status}"
    gw_rec = {"api_status_ok": True}
    if api_key:
        st_gw, r_gw, dt_gw = http_json(
            "http://127.0.0.1:3000/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "Reply with exactly: GW_OK"}],
                "temperature": 0,
                "max_tokens": 16,
                "reasoning_effort": "none",
            },
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=60,
        )
        gw_ans = r_gw["choices"][0]["message"]["content"].strip()
        assert "GW_OK" in gw_ans, f"Bad :3000 reply: {gw_ans!r}"
        gw_rec["chat_ok"] = True
        gw_rec["wall_s"] = round(dt_gw, 2)
        gw_rec["reply"] = gw_ans
    report["checks"]["gateway_3000"] = gw_rec
    print(f"[5/7] Gateway :3000 OK: {gw_rec}")

    # 6. Monitor :8090 check (/api/snapshot; auto-detect bound IP since x99-monitor binds to Tailscale IP)
    mon_urls = ["http://127.0.0.1:8090/api/snapshot"]
    ss_out = subprocess.run(["ss", "-tln"], capture_output=True, text=True).stdout
    for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+):8090\b", ss_out):
        u = f"http://{m.group(1)}:8090/api/snapshot"
        if u not in mon_urls:
            mon_urls.insert(0, u)
    mon_err = None
    st_m, mon, mon_url_ok = 0, {}, ""
    for u in mon_urls:
        try:
            st_m, mon, _ = http_json(u, timeout=10)
            mon_url_ok = u
            break
        except Exception as e:
            mon_err = e
    assert mon_url_ok, f"Monitor :8090 unreachable on {mon_urls}: {mon_err}"
    mon_strata = mon.get("strata") or {}
    mon_eng = mon_strata.get("engine") or {}
    assert st_m == 200 and mon_strata.get("online") is True, f"Monitor :8090 strata offline: {mon_strata}"
    assert mon_eng.get("model") == MODEL, f"Monitor :8090 model mismatch: {mon_eng}"
    report["checks"]["monitor_8090"] = {
        "ok": True,
        "url": mon_url_ok,
        "model": mon_eng.get("model"),
        "max_context": mon_eng.get("max_context"),
    }
    print(f"[6/7] Monitor :8090 ({mon_url_ok}) OK: model={mon_eng.get('model')} max_context={mon_eng.get('max_context')}")

    # 7. Hardware guardrails + QFN rollback invariants + log checks
    vram_after2 = read_gpu_stats()
    mem = read_meminfo()
    qfn_intact = "N/A (35B-only host)"
    if (DATA / "current").exists():
        assert (DATA / "current").resolve(strict=True) == QFN_REL, "QFN current symlink altered!"
        assert (DATA / "current-profile").read_text().strip() == "tier-d-par2", "QFN current-profile altered!"
        if QFN_TABLE.exists():
            assert sha256_file(QFN_TABLE) == QFN_TABLE_SHA, "QFN rocBLAS table altered!"
        qfn_intact = "INTACT"

    # Assert CPU vision added ~0 MiB VRAM (allow <=16 MiB driver jitter)
    vram_before_map = {g["card"]: g["vram_used_mib"] for g in vram_before}
    vram_deltas = {}
    for g in vram_after2:
        delta = g["vram_used_mib"] - vram_before_map.get(g["card"], g["vram_used_mib"])
        vram_deltas[g["card"]] = delta
        assert delta <= 16, f"Unexpected VRAM growth after vision on {g['card']}: +{delta} MiB"

    qlog = DATA / "strata-q4lite-par4-512k.log"
    assert qlog.exists(), f"Missing engine log: {qlog}"
    full_txt = qlog.read_text(errors="replace")
    # serve.server appends across restarts; slice from the latest engine boot marker
    marker = "strata generate: R4 hit path ON"
    idx = full_txt.rfind("strata mtp: skipped unused")
    if idx < 0:
        idx = full_txt.rfind(marker)
    log_txt = full_txt[idx:] if idx >= 0 else full_txt
    log_checks = {
        "resident_10240": "10240 of 10240" in log_txt or "10240 resident experts" in log_txt,
        "no_loan": "no loan" in log_txt,
        "trained_ctx_262144_warnings": log_txt.count("trained context of 262144"),
        "kv_overflow": log_txt.count("KV OVERFLOW"),
        "nonfinite": log_txt.lower().count("nonfinite"),
    }
    assert log_checks["resident_10240"], "Engine log missing '10240 of 10240'!"
    assert log_checks["no_loan"], "Engine log missing 'no loan'!"
    assert log_checks["trained_ctx_262144_warnings"] == 0, f"Unexpected 262144 warnings: {log_checks}"
    assert log_checks["kv_overflow"] == 0, f"KV OVERFLOW detected: {log_checks}"
    assert log_checks["nonfinite"] == 0, f"nonfinite detected: {log_checks}"

    report["checks"]["guardrails"] = {
        "mem_mib": mem,
        "gpu_before_vision": vram_before,
        "gpu_after_vision": vram_after2,
        "vision_vram_delta_mib": vram_deltas,
        "qfn_rollback_intact": qfn_intact,
        "engine_log": log_checks,
    }
    print(f"[7/7] Guardrails OK: MemAvail={mem.get('MemAvailable')}MiB vision_vram_delta={vram_deltas} Log={log_checks} QFN_rollback={qfn_intact}")
    print("\nALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
