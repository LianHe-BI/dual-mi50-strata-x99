#!/usr/bin/env python3
"""End-to-end production acceptance verifier for Qwen4-35B-A3B (x99-p18-q4lite-v2.2.3 + CPU AVX2 Vision).
Verifies :8080 (Strata), :3000 (x99-api-tap -> new-api :3001), :8090 (x99-monitor),
end-to-end multimodal vision (64x64 red PNG + 800x480 real photo), hardware guardrails,
and QFN rollback entry presence (symlink + executable + profile + rocBLAS table).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
import zlib

DATA = Path(os.environ.get("DATA_DIR", str(Path.home() / "strata-data")))
QFN_RELEASE = os.environ.get("QFN_RELEASE", "").strip()
QFN_TABLE = DATA / "tuning/gfx906-rocblas-5.5.0.cd957402309.txt"
MODEL = "qwen4-35b-a3b"
VEGA20_DEV_IDS = {"0x66a0", "0x66a1", "0x66a2", "0x66a3", "0x66a7", "0x66af"}
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 120.0):
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data else "GET")
    t0 = time.monotonic()
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw), time.monotonic() - t0


def make_red64_png() -> bytes:
    w, h = 64, 64
    raw = b"".join(b"\x00" + bytes((230, 20, 20)) * w for _ in range(h))
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def count_kv_overflow(log_txt: str) -> int:
    """Count KV streaming overflow lines across both legacy ('KV OVERFLOW') and current Strata log formats."""
    return sum(
        1
        for line in log_txt.splitlines()
        if "KV OVERFLOW" in line or ("KV streaming:" in line and "OVERFLOW" in line)
    )


def slice_latest_boot_log(full_txt: str) -> str:
    """Slice serve.server's append-only engine log starting from the latest engine boot marker.
    Guards against a non-MTP boot appended after an earlier MTP boot (>16 KiB after the last MTP marker).
    """
    marker = "strata generate: R4 hit path ON"
    idx = full_txt.rfind("strata mtp: skipped unused")
    idx_r4 = full_txt.rfind(marker)
    if idx < 0 or (idx_r4 >= 0 and idx_r4 - idx > 16384):
        idx = idx_r4
    return full_txt[idx:] if idx >= 0 else full_txt


def resolve_engine_log() -> Path:
    candidates: list[Path] = []
    prof_state = DATA / "current-q4lite-profile"
    if prof_state.is_file():
        prof = prof_state.read_text(errors="replace").strip()
        if prof:
            candidates.append(DATA / f"strata-{prof}.log")
    candidates.append(DATA / "strata-q4lite-par4-512k.log")
    for p in candidates:
        if p.is_file():
            return p
    globs = sorted(DATA.glob("strata-q4lite-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if globs:
        return globs[0]
    return candidates[0]


def check_qfn_rollback(
    data_dir: Path | None = None,
    expected_release: str | None = None,
    qfn_table: Path | None = None,
) -> str:
    """Verify QFN rollback entry presence only (symlink, executable, profile, rocBLAS table).
    Does NOT run full release SHA256SUMS integrity verification or live switchover testing.
    """
    data_p = data_dir if data_dir is not None else DATA
    exp_rel = QFN_RELEASE if expected_release is None else expected_release.strip()
    tbl = qfn_table if qfn_table is not None else (data_p / "tuning/gfx906-rocblas-5.5.0.cd957402309.txt")
    cur_link = data_p / "current"
    if not cur_link.is_symlink() and not cur_link.exists():
        return "N/A (35B-only host)"

    cur_rel = cur_link.resolve(strict=True)
    releases_root = (data_p / "releases").resolve(strict=True)
    assert cur_rel.is_dir() and cur_rel.parent == releases_root, (
        f"QFN current symlink does not point into {releases_root}: {cur_rel}"
    )
    if exp_rel:
        want_rel = (releases_root / exp_rel).resolve(strict=True)
        assert cur_rel == want_rel, f"QFN current symlink altered: {cur_rel} != {want_rel}"
    qfn_bin = cur_rel / "bin/strata-x99-p12-full"
    assert qfn_bin.is_file() and os.access(qfn_bin, os.X_OK), (
        f"QFN release missing executable bin/strata-x99-p12-full: {qfn_bin}"
    )

    qfn_prof_file = data_p / "current-profile"
    if qfn_prof_file.is_file():
        qfn_prof = qfn_prof_file.read_text().strip()
        valid_profiles = {"tier-d-par2", "tier-c-solo"}
        prof_dir = cur_rel / "profiles"
        if prof_dir.is_dir():
            valid_profiles |= {p.stem for p in prof_dir.glob("*.env")}
        assert qfn_prof in valid_profiles, (
            f"QFN current-profile altered: {qfn_prof!r} (expected one of {sorted(valid_profiles)})"
        )
    assert tbl.is_file() and tbl.stat().st_size > 0, f"QFN rocBLAS table missing or empty: {tbl}"
    return f"PRESENT ({cur_rel.name})"


def read_gpu_stats(drm_root: Path | None = None) -> list[dict]:
    root = drm_root if drm_root is not None else Path(os.environ.get("DRM_ROOT", "/sys/class/drm"))
    out = []
    for cdir in sorted(root.glob("card[0-9]*")):
        if not re.fullmatch(r"card\d+", cdir.name):
            continue
        dev = cdir / "device"
        vendor_p = dev / "vendor"
        dev_id_p = dev / "device"
        if vendor_p.is_file() and vendor_p.read_text().strip().lower() != "0x1002":
            continue
        if dev_id_p.is_file() and dev_id_p.read_text().strip().lower() not in VEGA20_DEV_IDS:
            continue
        hw_list = sorted((dev / "hwmon").glob("hwmon*")) if (dev / "hwmon").exists() else []
        vram_u = dev / "mem_info_vram_used"
        vram_t = dev / "mem_info_vram_total"
        if not hw_list or not vram_u.exists() or not vram_t.exists():
            continue
        hw = hw_list[0]
        uid_p = dev / "unique_id"
        uid_raw = uid_p.read_text().strip().lower() if uid_p.is_file() else ""
        if uid_raw.startswith("0x"):
            uid_raw = uid_raw[2:]
        uid = re.sub(r"[^0-9a-f]", "", uid_raw)
        bdf = ""
        uev_p = dev / "uevent"
        if uev_p.is_file():
            for ln in uev_p.read_text(errors="replace").splitlines():
                if ln.startswith("PCI_SLOT_NAME="):
                    bdf = ln.split("=", 1)[1].strip().lower()
                    break
        if not bdf:
            real_name = dev.resolve().name.lower()
            if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", real_name):
                bdf = real_name
        rec = {
            "card": cdir.name,
            "uid": uid,
            "bdf": bdf,
            "vram_used_mib": int(vram_u.read_text().strip()) // 1048576,
            "vram_total_mib": int(vram_t.read_text().strip()) // 1048576,
        }
        for name, fn, div in [
            ("junc_c", "temp2_input", 1000),
            ("edge_c", "temp1_input", 1000),
            ("power_cap_w", "power1_cap", 1000000),
            ("pwm1", "pwm1", 1),
        ]:
            fp = hw / fn
            if fp.exists():
                rec[name] = int(fp.read_text().strip()) // div
        out.append(rec)
    return out


def check_vision_vram_delta(
    before: list[dict],
    after: list[dict],
    label: str,
    min_cards: int = 2,
    max_delta_mib: int = 64,
) -> dict[str, int]:
    assert len(before) >= min_cards, f"[{label}] Expected >={min_cards} MI50 GPUs before vision, found {len(before)}"
    assert len(after) == len(before), f"[{label}] MI50 GPU count changed: before={len(before)} after={len(after)}"

    def _valid_nonzero_uid(g: dict) -> bool:
        u = (g.get("uid") or "").strip().lower()
        return bool(u) and any(ch != "0" for ch in u)

    use_uid = (
        all(_valid_nonzero_uid(g) for g in before)
        and all(_valid_nonzero_uid(g) for g in after)
        and len({g["uid"] for g in before}) == len(before)
        and len({g["uid"] for g in after}) == len(after)
    )
    use_bdf = (
        not use_uid
        and all(bool(g.get("bdf")) for g in before)
        and all(bool(g.get("bdf")) for g in after)
        and len({g["bdf"] for g in before}) == len(before)
        and len({g["bdf"] for g in after}) == len(after)
    )

    def key_of(g: dict) -> str:
        if use_uid:
            return g["uid"]
        if use_bdf:
            return g["bdf"]
        return g["card"]

    before_map = {key_of(g): g for g in before}
    after_map = {key_of(g): g for g in after}
    assert len(before_map) == len(before) and len(after_map) == len(after), (
        f"[{label}] Duplicate GPU identifier collapsed entries: before={len(before)}->{len(before_map)}, after={len(after)}->{len(after_map)}"
    )
    assert set(before_map.keys()) == set(after_map.keys()), (
        f"[{label}] MI50 GPU set mismatch: before={sorted(before_map)} after={sorted(after_map)}"
    )
    deltas: dict[str, int] = {}
    for k, g_after in after_map.items():
        delta = g_after["vram_used_mib"] - before_map[k]["vram_used_mib"]
        deltas[g_after["card"]] = delta
        assert delta <= max_delta_mib, (
            f"[{label}] Unexpected VRAM growth after vision on {g_after['card']} (id={k}): +{delta} MiB"
        )
    return deltas


def _discover_port_urls(port: int, path: str, explicit_env: str = "") -> list[str]:
    if explicit_env:
        base = explicit_env.rstrip("/")
        if path and not base.endswith(path):
            return [base + path]
        return [base]
    urls = [f"http://127.0.0.1:{port}{path}"]
    if shutil.which("ss"):
        ss_out = subprocess.run(["ss", "-tln"], capture_output=True, text=True).stdout
        for m in re.finditer(rf"(\d+\.\d+\.\d+\.\d+):{port}\b", ss_out):
            ip = m.group(1)
            if ip == "0.0.0.0":
                continue
            u = f"http://{ip}:{port}{path}"
            if u not in urls:
                urls.insert(0, u)
    return urls


def read_meminfo() -> dict:
    want = {}
    for ln in Path("/proc/meminfo").read_text().splitlines():
        for k in ("MemAvailable", "Mlocked", "SwapTotal", "SwapFree"):
            if ln.startswith(k + ":"):
                want[k] = int(ln.split()[1]) // 1024  # MiB
    return want


def main(argv: list[str] | None = None) -> int:
    if not __debug__:
        raise RuntimeError("Verification requires Python assertions")
    ap = argparse.ArgumentParser(description="End-to-end production acceptance verifier for Qwen4-35B-A3B.")
    ap.add_argument("api_key", nargs="?", default="", help="Optional New API Bearer token for :3000 auth chat check")
    ap.add_argument("--engine-only", action="store_true", help="Skip :3000 gateway and :8090 monitor checks (standalone :8080 deployment)")
    args = ap.parse_args(argv)
    api_key = args.api_key.strip()
    if api_key.startswith("[") and api_key.endswith("]"):
        raise SystemExit(
            f"ERROR: API key argument looks like a doc placeholder ({api_key!r}). "
            "Omit the argument to skip auth chat, or pass a real sk-... token."
        )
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
    deltas_v1 = check_vision_vram_delta(vram_before, vram_after1, "vision_red64")
    report["checks"]["vision_red64"] = {"ok": True, "wall_s": round(dt_v1, 2), "reply": ans_v1, "vram_delta_mib": deltas_v1}
    print(f"[3/7] Direct :8080 vision 64x64 OK ({dt_v1:.2f}s, vram_delta={deltas_v1}): {ans_v1!r}")

    # 4. Direct :8080 vision 800x480 real image (if present)
    img800 = DATA / "vision-test-800.png"
    deltas_v2: dict[str, int] | None = None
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
        vram_after_v2 = read_gpu_stats()
        deltas_v2 = check_vision_vram_delta(vram_before, vram_after_v2, "vision_800x480", max_delta_mib=64)
        deltas_step = check_vision_vram_delta(vram_after1, vram_after_v2, "vision_800x480_incr", max_delta_mib=32)
        report["checks"]["vision_800x480"] = {
            "ok": True,
            "wall_s": round(dt_v2, 2),
            "reply": ans_v2[:120],
            "vram_delta_mib": deltas_v2,
            "vram_step_delta_mib": deltas_step,
        }
        print(f"[4/7] Direct :8080 vision 800x480 OK ({dt_v2:.2f}s, vram_delta={deltas_v2}, step_delta={deltas_step}): {ans_v2[:80]!r}")
    else:
        print("[4/7] SKIP 800x480 (file not found)")

    # 5. Gateway :3000 (x99-api-tap -> new-api :3001) + :8090 monitor
    if args.engine_only:
        report["checks"]["gateway_3000"] = {"skipped": True, "reason": "--engine-only"}
        print("[5/7] SKIP Gateway :3000 (--engine-only)")
        report["checks"]["monitor_8090"] = {"skipped": True, "reason": "--engine-only"}
        print("[6/7] SKIP Monitor :8090 (--engine-only)")
    else:
        gw_urls = _discover_port_urls(3000, "/api/status", os.environ.get("NEWAPI_BASE", "").strip())
        gw_err = None
        st_na, na_status, gw_base_ok = 0, {}, ""
        for u in gw_urls:
            try:
                st_na, na_status, _ = http_json(u, timeout=10)
                gw_base_ok = u[:-len("/api/status")] if u.endswith("/api/status") else u.rstrip("/")
                break
            except Exception as e:
                gw_err = e
        assert gw_base_ok, f"Gateway :3000 unreachable on {gw_urls}: {gw_err}"
        assert st_na == 200 and na_status.get("success") is True, f"Bad {gw_base_ok}/api/status: {na_status}"
        gw_rec = {"api_status_ok": True, "url": gw_base_ok}
        if api_key:
            st_gw, r_gw, dt_gw = http_json(
                f"{gw_base_ok}/v1/chat/completions",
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

        # 6. Monitor :8090 check (/api/snapshot; supports MONITOR_URL or auto-detect bound IP)
        mon_urls = _discover_port_urls(8090, "/api/snapshot", os.environ.get("MONITOR_URL", "").strip())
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

    # 7. Hardware guardrails + QFN rollback entry presence + log checks
    vram_after2 = read_gpu_stats()
    mem = read_meminfo()
    qfn_entry = check_qfn_rollback(DATA, QFN_RELEASE, QFN_TABLE)
    vram_deltas = deltas_v2 if deltas_v2 is not None else deltas_v1

    qlog = resolve_engine_log()
    assert qlog.exists(), f"Missing engine log: {qlog}"
    full_txt = qlog.read_text(errors="replace")
    log_txt = slice_latest_boot_log(full_txt)
    log_checks = {
        "resident_10240": "10240 of 10240" in log_txt or "10240 resident experts" in log_txt,
        "no_loan": "no loan" in log_txt,
        "trained_ctx_262144_warnings": log_txt.count("trained context of 262144"),
        "kv_overflow": count_kv_overflow(log_txt),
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
        "qfn_rollback_entry": qfn_entry,
        "qfn_rollback_entry_scope": "symlink + executable + profile + rocBLAS table presence only (not full release SHA256SUMS)",
        "engine_log": log_checks,
    }
    print(
        f"[7/7] Guardrails OK: MemAvail={mem.get('MemAvailable')}MiB "
        f"vision_vram_delta={vram_deltas} Log={log_checks} "
        f"QFN_rollback_entry={qfn_entry} (symlink+bin+profile+table only; full SHA256SUMS not run)"
    )
    if deltas_v2 is None or args.engine_only:
        print("\nPARTIAL: skipped", "800x480" if deltas_v2 is None else "", "gateway/monitor" if args.engine_only else "")
    else:
        print("\nALL_CHECKS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
