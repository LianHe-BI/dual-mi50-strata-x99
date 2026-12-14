#!/usr/bin/env bash
# End-to-end verification gate for x99-p12-full (health, New API, short chat, 2K prefill, Vision,
# hardware guardrails, optional --byield and --oversize tests).
set -euo pipefail

RUN_BYIELD=0
RUN_OVERSIZE=0
ENGINE_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --byield) RUN_BYIELD=1 ;;
    --oversize) RUN_OVERSIZE=1 ;;
    --all) RUN_BYIELD=1; RUN_OVERSIZE=1 ;;
    --engine-only) ENGINE_ONLY=1 ;;
    *) echo "Unknown arg: $arg" >&2; exit 2 ;;
  esac
done

DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
python3 -E - "$RUN_BYIELD" "$RUN_OVERSIZE" "$DATA_DIR" "$ENGINE_ONLY" <<'PY'
import base64, concurrent.futures, json, os, pathlib, re, shutil, struct, subprocess, sys, time, urllib.request, zlib

run_byield = sys.argv[1] == "1"
run_oversize = sys.argv[2] == "1"
data_dir = pathlib.Path(sys.argv[3])
engine_only = sys.argv[4] == "1"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def read_log_delta_bytes(path: pathlib.Path, byte_offset: int) -> str:
    size = path.stat().st_size
    start = byte_offset if 0 <= byte_offset <= size else 0
    with path.open("rb") as f:
        f.seek(start)
        return f.read().decode("utf-8", errors="replace")


def slice_latest_boot_log(full_txt: str) -> str:
    for marker in (
        "strata serve: conversation cache: tiered policy on",
        "strata serve: conversation cache: SSD tier in",
        "strata generate:",
    ):
        idx = full_txt.rfind(marker)
        if idx >= 0:
            return full_txt[idx:]
    return full_txt

def post_chat(url, messages, max_tokens=32, temperature=0.0, timeout=600, extra=None):
    payload = {
        "model": "qwen3.8-flash-next",
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    if extra:
        payload.update(extra)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    with opener.open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    dt = time.monotonic() - t0
    msg = data["choices"][0]["message"]
    content = (msg.get("content") or "").strip()
    usage = data.get("usage") or {}
    return dt, content, usage

def make_red_png_64():
    w, h = 64, 64
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

def make_filler_lines(tag, n_lines):
    unit = f"[{tag}] Deterministic verification block for x99 strata pipeline cache and preemption gate."
    return "\n".join(f"L{i:05d} {unit} checksum={(i * 2654435761) & 0xffff:04x}" for i in range(max(1, n_lines)))

def make_filler_tokens(tag, target_tokens, toks_per_line):
    n_lines = max(1, int(round(target_tokens / toks_per_line)))
    return make_filler_lines(tag, n_lines)

print("=== [1] Health & New API check ===", flush=True)
with opener.open("http://127.0.0.1:8080/health", timeout=5) as r:
    h = json.loads(r.read().decode("utf-8"))
assert h.get("status") == "ok" and h.get("loaded") is True, h
print("strata :8080/health OK:", h, flush=True)

if engine_only:
    print("new-api :3000/api/status SKIP (--engine-only)", flush=True)
else:
    gw_base = os.environ.get("NEWAPI_BASE", "").strip().rstrip("/") or "http://127.0.0.1:3000"
    with opener.open(f"{gw_base}/api/status", timeout=5) as r:
        na = json.loads(r.read().decode("utf-8"))
    assert na.get("success") is True, na
    print(f"new-api {gw_base}/api/status OK", flush=True)

print("\n=== [2] Short chat smoke ===", flush=True)
dt, text, u = post_chat(
    "http://127.0.0.1:8080/v1/chat/completions",
    [{"role": "user", "content": "Reply with exactly OK and nothing else."}],
    max_tokens=16,
    extra={"chat_template_kwargs": {"enable_thinking": False}},
)
print(f"short chat: {dt:.2f}s text={text!r} usage={u}", flush=True)
assert "ok" in text.lower(), text

print("\n=== [3] 2K prefill smoke & exact tokenizer calibration ===", flush=True)
nonce = f"PF2K-{int(time.time())}"
cal_lines = 80
dt, text, u = post_chat(
    "http://127.0.0.1:8080/v1/chat/completions",
    [{"role": "user", "content": make_filler_lines(nonce, cal_lines) + "\nReply with exactly PREFILL_OK."}],
    max_tokens=16,
    extra={"chat_template_kwargs": {"enable_thinking": False}},
)
ptok = int(u.get("prompt_tokens", 0))
toks_per_line = max(10.0, (ptok - 35) / float(cal_lines))
print(f"2K prefill: {dt:.2f}s prompt_tokens={ptok} calibrated={toks_per_line:.2f} tok/line text={text!r}", flush=True)
assert ptok >= 1800, u

print("\n=== [4] Vision 64x64 red PNG smoke ===", flush=True)
b64_png = base64.b64encode(make_red_png_64()).decode("ascii")
dt, text, u = post_chat(
    "http://127.0.0.1:8080/v1/chat/completions",
    [{
        "role": "user",
        "content": [
            {"type": "text", "text": "What single color is this image? Answer in one English word."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_png}"}},
        ],
    }],
    max_tokens=16,
    extra={"chat_template_kwargs": {"enable_thinking": False}},
)
print(f"vision red PNG: {dt:.2f}s text={text!r}", flush=True)
assert "red" in text.lower(), text

print("\n=== [5] Hardware & Memory guardrails ===", flush=True)
mem = {}
for l in open("/proc/meminfo"):
    k, v = l.split(":", 1)
    if k in ("MemAvailable", "Mlocked", "SwapTotal", "SwapFree"):
        mem[k] = int(v.strip().split()[0]) // 1024
print("RAM (MiB):", mem, flush=True)
assert mem["MemAvailable"] >= 1500, mem
def load_guard_caps(conf_path: pathlib.Path) -> tuple[int | None, dict[str, int]]:
    default_cap = None
    per_uid: dict[str, int] = {}
    if not conf_path.is_file():
        return default_cap, per_uid
    for raw in conf_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if not v.isdigit():
            continue
        if k.upper() == "DEFAULT_CAP_W":
            default_cap = int(v)
        elif k.upper().startswith("CAP_"):
            per_uid[k[4:].lower()] = int(v)
    return default_cap, per_uid

guard_conf = pathlib.Path(os.environ.get("MI50_GUARD_CONF", "/etc/mi50-guard.conf"))
guard_default_cap, guard_uid_caps = load_guard_caps(guard_conf)
expect_pwm_env = os.environ.get("EXPECT_PWM", "").strip()
expect_pwm = int(expect_pwm_env) if expect_pwm_env.isdigit() else None
drm_root = pathlib.Path(os.environ.get("DRM_ROOT", "/sys/class/drm"))

VEGA20_DEV_IDS = {"0x66a0", "0x66a1", "0x66a2", "0x66a3", "0x66a7", "0x66af"}
mi50_checked = 0
for card_p in sorted(drm_root.glob("card[0-9]*")):
    if not re.fullmatch(r"card\d+", card_p.name):
        continue
    dev_dir = card_p / "device"
    vendor_p = dev_dir / "vendor"
    dev_id_p = dev_dir / "device"
    if vendor_p.is_file() and vendor_p.read_text().strip().lower() != "0x1002":
        continue
    if dev_id_p.is_file() and dev_id_p.read_text().strip().lower() not in VEGA20_DEV_IDS:
        continue
    hws = sorted((dev_dir / "hwmon").glob("hwmon*"))
    if not hws or not (hws[0] / "power1_cap").is_file() or not (hws[0] / "pwm1").is_file():
        continue
    hw = hws[0]
    temp_p = (hw / "temp2_input") if (hw / "temp2_input").is_file() else (hw / "temp1_input")
    if not temp_p.is_file():
        continue
    temp_lbl = "junc" if temp_p.name == "temp2_input" else "edge"
    uid_p = dev_dir / "unique_id"
    uid = re.sub(r"[^0-9a-fA-F]", "", uid_p.read_text().strip()).lower() if uid_p.is_file() else ""
    cap = int((hw / "power1_cap").read_text().strip()) // 1000000
    junc = int(temp_p.read_text().strip()) // 1000
    pwm = int((hw / "pwm1").read_text().strip())
    exp_cap = guard_uid_caps.get(uid, guard_default_cap)
    print(f"{card_p.name}: uid={uid or 'n/a'} cap={cap}W (expect={exp_cap if exp_cap is not None else '100..250'}W) {temp_lbl}={junc}C pwm1={pwm}", flush=True)
    if exp_cap is not None:
        assert cap == exp_cap, f"{card_p.name} cap={cap}W != {exp_cap}W from {guard_conf}"
    else:
        assert 100 <= cap <= 250, f"{card_p.name} cap={cap}W out of safe range [100, 250]W"
    assert junc < 100, f"{card_p.name} {temp_lbl} temp too high: {junc}C"
    assert 0 <= pwm <= 255, f"{card_p.name} invalid pwm1={pwm}"
    if expect_pwm is not None:
        assert pwm == expect_pwm, f"{card_p.name} pwm1={pwm} != EXPECT_PWM={expect_pwm}"
    elif pwm != 255:
        print(f"WARNING: {card_p.name} pwm1={pwm} (mi50-thermal-guard defaults to 255; set EXPECT_PWM={pwm} if using custom fan curve)", flush=True)
    mi50_checked += 1
assert mi50_checked >= 2, f"Expected >=2 MI50 cards with hwmon power1_cap+pwm1, found {mi50_checked}"

log_candidates = sorted(data_dir.glob("strata-coder-x99-p12-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
log_path = log_candidates[0] if log_candidates else None
assert log_path is not None, (
    f"Expected QFN engine log under {data_dir}/strata-coder-x99-p12-*.log (set DATA_DIR if installed elsewhere)"
)
log_txt = slice_latest_boot_log(log_path.read_text(errors="replace"))
b512 = log_txt.count("below 512")
print(f"active log {log_path.name} (latest boot): below_512_warnings={b512}", flush=True)
assert b512 == 0, b512
partial_reasons: list[str] = []

if run_byield:
    print("\n=== [6] BYIELD short-request preemption gate (68K cold prefill + concurrent short query) ===", flush=True)
    assert log_path is not None
    tag = f"BYIELD-{int(time.time())}"
    long_prompt = make_filler_tokens(tag, 68000, toks_per_line) + "\nReply with exactly LONG_DONE."
    short_prompt = f"[{tag}-SHORT] Reply with exactly SHORT_OK."
    log_pos = log_path.stat().st_size
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_long = ex.submit(post_chat, "http://127.0.0.1:8080/v1/chat/completions",
                           [{"role": "user", "content": long_prompt}], 16, 0.0, 360, {"chat_template_kwargs": {"enable_thinking": False}})
        time.sleep(4.0)
        f_short = ex.submit(post_chat, "http://127.0.0.1:8080/v1/chat/completions",
                            [{"role": "user", "content": short_prompt}], 16, 0.0, 120, {"chat_template_kwargs": {"enable_thinking": False}})
        dt_s, txt_s, u_s = f_short.result()
        dt_l, txt_l, u_l = f_long.result()
    print(f"BYIELD short: {dt_s:.2f}s text={txt_s!r} usage={u_s}", flush=True)
    print(f"BYIELD long : {dt_l:.2f}s text={txt_l!r} usage={u_l}", flush=True)
    assert dt_s < dt_l * 0.65 and dt_s < 35.0, f"Short request did not preempt long prefill: short={dt_s:.2f}s long={dt_l:.2f}s"
    delta = read_log_delta_bytes(log_path, log_pos)
    yields = [l for l in delta.splitlines() if "gives way at" in l]
    print(f"BYIELD log hits ({len(yields)}):", yields[:3], flush=True)
    assert len(yields) >= 1, "Expected 'gives way at' in engine log"

if run_oversize:
    print("\n=== [7] #6936 Oversize direct-to-NVMe spill gate (~258K > 4 GiB RAM cap -> forced 2-slot evict -> SSD restore) ===", flush=True)
    assert log_path is not None
    tagA = f"OVER-A-{int(time.time())}"
    secretA = "SAPPHIRE-6936-ALPHA"
    # Calibrate the actual tag, including its tokenizer-dependent prefix.
    def first_turn(n):
        return (f"Remember this exact codeword: {secretA}.\n" + make_filler_lines(tagA, n)
                + "\nReply with exactly ACK_A.")
    def count_prompt(n):
        return post_chat("http://127.0.0.1:8080/v1/chat/completions",
                         [{"role": "user", "content": first_turn(n)}], 1, 0.0, 90,
                         {"chat_template_kwargs": {"enable_thinking": False}, "strata_checkpoint": False})[2]["prompt_tokens"]
    small, large = count_prompt(16), count_prompt(272)
    assert large > small
    bodyA = first_turn(16 + round((258000 - small) * 256 / (large - small)))
    log_pos = log_path.stat().st_size
    oversize_t0 = time.time()

    print("Sending Session A (~258K)...", flush=True)
    dtA1, tA1, uA1 = post_chat("http://127.0.0.1:8080/v1/chat/completions",
                               [{"role": "user", "content": bodyA}],
                               16, 0.0, 600, {"chat_template_kwargs": {"enable_thinking": False}})
    print(f"Session A turn 1: {dtA1:.2f}s prompt={uA1.get('prompt_tokens')} text={tA1!r}", flush=True)
    assert uA1.get("prompt_tokens", 0) >= 250000, f"Expected >=250K prompt_tokens to exceed 4 GiB budget, got {uA1}"

    print("Forcing Session A out of active slot via 2 concurrent short sessions (fills both parallel=2 slots)...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        fB = ex.submit(post_chat, "http://127.0.0.1:8080/v1/chat/completions",
                       [{"role": "user", "content": f"[{tagA}-EVICT-B] Count from 1 to 35 separated by spaces."}],
                       80, 0.0, 120, {"chat_template_kwargs": {"enable_thinking": False}})
        time.sleep(0.15)
        fC = ex.submit(post_chat, "http://127.0.0.1:8080/v1/chat/completions",
                       [{"role": "user", "content": f"[{tagA}-EVICT-C] Count from 101 to 135 separated by spaces."}],
                       80, 0.0, 120, {"chat_template_kwargs": {"enable_thinking": False}})
        dtB, _, _ = fB.result()
        dtC, _, _ = fC.result()
    print(f"Evictors finished: B={dtB:.2f}s C={dtC:.2f}s", flush=True)

    # Only accept this snapshot, after its own write has finished. Smaller
    # BYIELD victims may already have produced a log entry and a new file.
    spill_dir = data_dir / "conversation-spill"
    deadline = time.monotonic() + 90
    target = None
    while True:
        delta = read_log_delta_bytes(log_path, log_pos)
        for match in re.finditer(r"direct-spilled (\d+) tokens.*?snapshot (\d+) MiB, held (\d+) MiB, budget (\d+) MiB", delta):
            tokens, size, held, budget = map(int, match.groups())
            if uA1["prompt_tokens"] <= tokens <= uA1["prompt_tokens"] + 16:
                assert size > budget, match.group()
                target = tokens
                break
        if target and re.search(rf"cache: spilled {target} tokens .*?to the SSD tier", delta):
            break
        assert time.monotonic() < deadline, f"Missing target direct-spill/write completion: {target}, prompt={uA1}"
        time.sleep(1)
    fresh_spill = []
    for path in spill_dir.rglob("*"):
        if path.suffix not in {".bin", ".session"} or not path.is_file():
            continue
        st = path.stat()
        if st.st_mtime >= oversize_t0 - 1 and st.st_size > budget * 1048576:
            fresh_spill.append(path)
    assert len(fresh_spill) == 1, f"Expected one fresh oversize file, got {fresh_spill}"
    print(f"Target {target} tokens, snapshot {size} MiB > {budget} MiB", flush=True)
    if shutil.which("fincore"):
        fc = subprocess.run(["fincore", "--bytes", "--noheadings", "-o", "RES,SIZE,FILE"] + [str(f) for f in fresh_spill[:5]],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print("fincore (newly written spill files):\n" + fc.stdout.strip(), flush=True)
        assert fc.returncode == 0, f"fincore failed (rc={fc.returncode}): {fc.stdout}"
        fincore_rows = 0
        for line in fc.stdout.strip().splitlines():
            parts = line.split()
            if parts and parts[0].isdigit():
                fincore_rows += 1
                assert int(parts[0]) == 0, f"Non-zero page cache on O_DIRECT spill file: {line}"
        assert fincore_rows >= 1, f"fincore produced no parseable rows: {fc.stdout!r}"
    elif os.environ.get("ALLOW_NO_FINCORE") == "1":
        print("WARNING: fincore not installed (util-linux); O_DIRECT page-cache gate skipped via ALLOW_NO_FINCORE=1", flush=True)
        partial_reasons.append("fincore_missing")
    else:
        raise AssertionError(
            "fincore not installed (install util-linux) — cannot verify O_DIRECT zero page-cache gate "
            "(or pass ALLOW_NO_FINCORE=1 to run as PARTIAL)"
        )

    # A separate admission drains the writer's completed RAM images.
    post_chat("http://127.0.0.1:8080/v1/chat/completions",
              [{"role": "user", "content": f"Drain-{tagA}: say OK"}], 4, 0.0, 60)
    recall_pos = log_path.stat().st_size
    print("Sending Session A turn 2 (recall codeword from NVMe SSD)...", flush=True)
    dtA2, tA2, uA2 = post_chat("http://127.0.0.1:8080/v1/chat/completions",
                               [{"role": "user", "content": bodyA},
                                {"role": "assistant", "content": tA1 or "ACK_A"},
                                {"role": "user", "content": "What was the exact codeword at the very top? Reply with codeword only."}],
                               32, 0.0, 420, {"chat_template_kwargs": {"enable_thinking": False}})
    print(f"Session A turn 2: {dtA2:.2f}s prompt={uA2.get('prompt_tokens')} text={tA2!r}", flush=True)
    assert secretA in (tA2 or ""), f"Session A turn 2 did not recall codeword {secretA!r}: {tA2!r}"

    delta = read_log_delta_bytes(log_path, log_pos)
    for l in delta.splitlines():
        if any(k in l for k in ["conversation cache:", "spilled", "direct-spilled", "restored", "skip parking", "below 512"]):
            print("  LOG:", l, flush=True)
    assert "below 512" not in delta, "Unexpected below 512 during oversize swap"
    recall = read_log_delta_bytes(log_path, recall_pos)
    assert not re.search(rf"took {target} tokens .*still in RAM", recall), "Writer RAM hit, not SSD"
    assert re.search(rf"cache: read {target} tokens .*back from the SSD tier", recall), "Missing SSD read"
    assert re.search(rf"prompt \d+ tokens = {target} reused", recall), "Missing restored prefix"
    assert "exceeds available budget" not in delta and "physical RAM admission" not in delta, "Unexpected budget/RAM skip parking during oversize swap"
    assert secretA in tA2, f"Codeword mismatch on SSD restore: expected {secretA!r} in {tA2!r}"
    assert dtA2 < dtA1 * 0.25, f"Session A turn 2 did not hit SSD cache: turn1={dtA1:.2f}s turn2={dtA2:.2f}s"

if partial_reasons:
    print(f"\n=== VERIFY FINISHED (PARTIAL: {', '.join(partial_reasons)}) ===", flush=True)
else:
    print("\n=== ALL REQUESTED VERIFY GATES PASSED ===", flush=True)
PY
