#!/usr/bin/env bash
# End-to-end verification gate for x99-p12-full (health, New API, short chat, 2K prefill, Vision,
# hardware guardrails, optional --byield and --oversize tests).
set -euo pipefail

RUN_BYIELD=0
RUN_OVERSIZE=0
for arg in "$@"; do
  case "$arg" in
    --byield) RUN_BYIELD=1 ;;
    --oversize) RUN_OVERSIZE=1 ;;
    --all) RUN_BYIELD=1; RUN_OVERSIZE=1 ;;
    *) echo "Unknown arg: $arg" >&2; exit 2 ;;
  esac
done

DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
python3 - "$RUN_BYIELD" "$RUN_OVERSIZE" "$DATA_DIR" <<'PY'
import base64, concurrent.futures, json, pathlib, shutil, struct, subprocess, sys, time, urllib.request, zlib

run_byield = sys.argv[1] == "1"
run_oversize = sys.argv[2] == "1"
data_dir = pathlib.Path(sys.argv[3])
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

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

with opener.open("http://127.0.0.1:3000/api/status", timeout=5) as r:
    na = json.loads(r.read().decode("utf-8"))
assert na.get("success") is True, na
print("new-api :3000/api/status OK", flush=True)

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
mi50_checked = 0
for card_p in sorted(pathlib.Path("/sys/class/drm").glob("card[0-9]*")):
    hws = sorted((card_p / "device" / "hwmon").glob("hwmon*"))
    if not hws or not (hws[0] / "power1_cap").is_file() or not (hws[0] / "pwm1").is_file():
        continue
    hw = hws[0]
    cap = int((hw / "power1_cap").read_text().strip()) // 1000000
    junc = int((hw / "temp2_input").read_text().strip()) // 1000
    pwm = int((hw / "pwm1").read_text().strip())
    print(f"{card_p.name}: cap={cap}W junc={junc}C pwm1={pwm}", flush=True)
    assert cap in (170, 180) and pwm == 255 and junc < 100, (card_p.name, cap, junc, pwm)
    mi50_checked += 1
assert mi50_checked >= 2, f"Expected >=2 MI50 cards with hwmon power1_cap+pwm1, found {mi50_checked}"

log_candidates = sorted(data_dir.glob("strata-coder-x99-p12-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
log_path = log_candidates[0] if log_candidates else None
if log_path:
    log_txt = log_path.read_text(errors="replace")
    b512 = log_txt.count("below 512")
    print(f"active log {log_path.name}: below_512_warnings={b512}", flush=True)
    assert b512 == 0, b512

if run_byield:
    print("\n=== [6] BYIELD short-request preemption gate (68K cold prefill + concurrent short query) ===", flush=True)
    tag = f"BYIELD-{int(time.time())}"
    long_prompt = make_filler_tokens(tag, 68000, toks_per_line) + "\nReply with exactly LONG_DONE."
    short_prompt = f"[{tag}-SHORT] Reply with exactly SHORT_OK."
    log_pos = log_path.stat().st_size if log_path else 0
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
    if log_path:
        delta = log_path.read_text(errors="replace")[log_pos:]
        yields = [l for l in delta.splitlines() if "gives way at" in l]
        print(f"BYIELD log hits ({len(yields)}):", yields[:3], flush=True)
        assert len(yields) >= 1, "Expected 'gives way at' in engine log"

if run_oversize:
    print("\n=== [7] #6936 Oversize direct-to-NVMe spill gate (~248K > 4 GiB RAM cap -> forced 2-slot evict -> SSD restore) ===", flush=True)
    tagA = f"OVER-A-{int(time.time())}"
    secretA = "SAPPHIRE-6936-ALPHA"
    # 248K tokens (~4,150 MiB > 4,096 MiB RAM budget, safely under 262,144 max_context)
    bodyA = f"Remember this exact codeword: {secretA}.\n" + make_filler_tokens(tagA, 248000, toks_per_line)
    log_pos = log_path.stat().st_size if log_path else 0

    print("Sending Session A (~248K cold)...", flush=True)
    dtA1, tA1, uA1 = post_chat("http://127.0.0.1:8080/v1/chat/completions",
                               [{"role": "user", "content": bodyA + "\nReply with exactly ACK_A."}],
                               16, 0.0, 600, {"chat_template_kwargs": {"enable_thinking": False}})
    print(f"Session A turn 1: {dtA1:.2f}s prompt={uA1.get('prompt_tokens')} text={tA1!r}", flush=True)
    assert uA1.get("prompt_tokens", 0) >= 242000, f"Expected >=242K prompt_tokens to exceed 4 GiB budget, got {uA1}"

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
    # Give async spill_writer a moment if it is flushing ~4 GiB at ~2 GB/s
    time.sleep(3.5)

    # Verify O_DIRECT zero page-cache footprint on NVMe spill files
    spill_dir = data_dir / "conversation-spill"
    spill_files = sorted(spill_dir.rglob("*.bin")) if spill_dir.is_dir() else []
    if spill_files and shutil.which("fincore"):
        fc = subprocess.run(["fincore", "--bytes", "--noheadings", "-o", "RES,SIZE,FILE"] + [str(f) for f in spill_files[-5:]],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print("fincore (latest spill files):\n" + fc.stdout.strip(), flush=True)
        for line in fc.stdout.strip().splitlines():
            parts = line.split()
            if parts and parts[0].isdigit():
                assert int(parts[0]) == 0, f"Non-zero page cache on O_DIRECT spill file: {line}"

    print("Sending Session A turn 2 (recall codeword from NVMe SSD)...", flush=True)
    dtA2, tA2, uA2 = post_chat("http://127.0.0.1:8080/v1/chat/completions",
                               [{"role": "user", "content": bodyA + "\nReply with exactly ACK_A."},
                                {"role": "assistant", "content": tA1 or "ACK_A"},
                                {"role": "user", "content": "What was the exact codeword at the very top? Reply with codeword only."}],
                               32, 0.0, 420, {"chat_template_kwargs": {"enable_thinking": False}})
    print(f"Session A turn 2: {dtA2:.2f}s prompt={uA2.get('prompt_tokens')} text={tA2!r}", flush=True)

    if log_path:
        delta = log_path.read_text(errors="replace")[log_pos:]
        for l in delta.splitlines():
            if any(k in l for k in ["conversation cache:", "spilled", "direct-spilled", "restored", "skip parking", "below 512"]):
                print("  LOG:", l, flush=True)
        assert "below 512" not in delta, "Unexpected below 512 during oversize swap"
        assert "direct-spilled" in delta, "Expected #6936 'direct-spilled' log entry for ~248K oversize snapshot"
        assert "exceeds available budget" not in delta and "physical RAM admission" not in delta, "Unexpected budget/RAM skip parking during oversize swap"
    assert secretA in tA2, f"Codeword mismatch on SSD restore: expected {secretA!r} in {tA2!r}"
    assert dtA2 < dtA1 * 0.25, f"Session A turn 2 did not hit SSD cache: turn1={dtA1:.2f}s turn2={dtA2:.2f}s"

print("\n=== ALL REQUESTED VERIFY GATES PASSED ===", flush=True)
PY
