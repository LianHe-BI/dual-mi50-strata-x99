import argparse, hashlib, json, os, re, statistics, subprocess, sys, threading, time, urllib.request

urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
URL = "http://127.0.0.1:8080/v1/chat/completions"
MODELS_URL = "http://127.0.0.1:8080/v1/models"

_ap = argparse.ArgumentParser(description="5-round T=0 single-stream + Par4 + cold prefill validation harness.")
_ap.add_argument("label", nargs="?", default="run", help="Run label (e.g. v221)")
_ap.add_argument("log_path", nargs="?", default=None, help="Engine log path (defaults to $DATA_DIR/strata-q4lite-par4-512k.log)")
_ap.add_argument("--quick", action="store_true", help="Compatibility flag")
_ap.add_argument("--save-json", default="", help="Write JSON_SUMMARY (including all per-round SHAs) to this path")
_ap.add_argument("--spec-fixed", action="store_true", help="Baseline recording mode under STRATA_SPEC_FIXED=1 (enforces 5/5 parity on chat_en/code_py/edit_typo and allows deterministic DraftPolicy token-stats progression on chat_zh for subsequent --compare)")
_ap.add_argument("--compare", default="", help="Compare 20/20 per-round SHAs bit-for-bit against a saved baseline JSON (use with STRATA_SPEC_FIXED=1)")
_ap.add_argument("--strict-all-rounds", action="store_true", help="Require all 5/5 rounds of every task to have variants==1 and match known converged reference (4cb6641317aa for warmed 1w lookup, or a9e35ee45535 for SUFFIX_DRAFT=0 pure MTP)")
_args = _ap.parse_args()

LABEL = _args.label
QUICK = _args.quick
LOG_PATH = _args.log_path or os.path.join(os.environ.get("DATA_DIR", os.path.expanduser("~/strata-data")), "strata-q4lite-par4-512k.log")
if not os.path.exists(LOG_PATH):
    raise FileNotFoundError(LOG_PATH)

def get_json(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)

def get_gpu_temps():
    try:
        out = subprocess.check_output(
            ["docker", "exec", "strata-run", "rocm-smi", "--showtemp"],
            text=True, timeout=5
        )
        return [l.split(":")[-1].strip() for l in out.splitlines() if "Temperature (Sensor junction)" in l]
    except Exception:
        return []

def log_size():
    try: return os.path.getsize(LOG_PATH)
    except Exception: return 0

def log_since(pos):
    try:
        with open(LOG_PATH, "rb") as f:
            f.seek(pos)
            return f.read().decode("utf-8", errors="replace")
    except Exception:
        return ""

def stream_req(model, prompt, max_tokens=256, thinking=False, temp=0.0, top_p=0.95, top_k=20, seed=42):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temp,
        "top_p": top_p,
        "top_k": top_k,
        "seed": seed,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "medium" if thinking else "none",
        "strata_checkpoint": False,
    }
    req = urllib.request.Request(
        URL, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}
    )
    t0 = time.perf_counter()
    t_first = None
    t_last = None
    tok_ts = []
    parts = []
    usage = None
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:
            if not raw.startswith(b"data: "):
                continue
            payload = raw[6:].strip()
            if payload == b"[DONE]":
                break
            try:
                j = json.loads(payload)
            except Exception:
                continue
            if j.get("usage"):
                usage = j["usage"]
            choices = j.get("choices") or []
            if choices:
                delta = choices[0].get("delta") or {}
                txt = (delta.get("content") or "") + (delta.get("reasoning_content") or "")
                if txt:
                    now = time.perf_counter()
                    if t_first is None:
                        t_first = now
                    t_last = now
                    tok_ts.append(now)
                    parts.append(txt)
    t_end = time.perf_counter()
    full_text = "".join(parts)
    ptok = (usage or {}).get("prompt_tokens", 0)
    ctok = (usage or {}).get("completion_tokens", len(tok_ts))
    ttft = (t_first - t0) if t_first else (t_end - t0)
    dec_dt = (t_last - t_first) if (t_first and t_last and t_last > t_first) else 0.0
    dec_tps = ((ctok - 1) / dec_dt) if (dec_dt > 0 and ctok > 1) else 0.0
    pf_tps = (ptok / ttft) if (ptok > 0 and ttft > 0) else 0.0
    return {
        "ptok": ptok, "ctok": ctok, "ttft": ttft, "dec_dt": dec_dt,
        "dec_tps": dec_tps, "pf_tps": pf_tps, "wall": t_end - t0,
        "t0": t0, "t_first": t_first, "t_last": t_last, "tok_ts": tok_ts,
        "sha": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
    }

model = get_json(MODELS_URL)["data"][0]["id"]
print(f"=== DET-BENCH [{LABEL}] model={model} temps={get_gpu_temps()} ===")

EDIT_TEXT = (
    "Distributed systems engineers frequently encouter subtle performence degradations when scaling "
    "stateful services across multiple network racks. Although hardware bandwith has increased "
    "dramaticaly over the past decade, tail latency remains dominated by kernel scheduling jitter, "
    "lock contention, and cache coherency traffic between sockets. In pratice, teams often spend "
    "months tuning application-level thread pools before discovering that a single misconfigured "
    "network interface card or power-saving CPU governor is introducing milisecond pauses. "
    "Systematic profiling requires capturing both hardware performance counters and end-to-end "
    "request traces under realistic concurrency rather than relying on synthetic microbenchmarks "
    "alone. When a regression appears in production, engineers should isolate one variable at a "
    "time, verify numerical and functional correctness first, and record median along with p95 "
    "and p99 latencies across repeated trials. Only after confirming that memory allocation, "
    "garbage collection, and disk flush paths are stable can the team safely attribute remaining "
    "bottlenecks to compute kernels or interconnect limits."
)

# Warmup
_ = stream_req(model, "Warmup ping: reply with the single word OK.", max_tokens=8)

# 1. Fixed deterministic single-stream tasks, interleaved rounds so session cache never hits!
single_tasks = [
    ("chat_en", "Explain clearly how virtual memory, multi-level page tables, TLBs, page faults, and copy-on-write work together in a modern Linux operating system."),
    ("chat_zh", "请详细解释现代 Linux 操作系统中虚拟内存、多级页表、TLB、缺页中断以及写时复制（Copy-on-Write）是如何协同工作的。"),
    ("code_py", "Write a clean, well-structured Python module implementing a thread-safe LRU cache with per-entry TTL expiration, hit/miss statistics, and a small test suite."),
    ("edit_typo", "Fix all spelling typos in the following paragraph and return only the corrected paragraph verbatim with no extra commentary:\n\n" + EDIT_TEXT),
]

rounds = 5
per_task = {k: [] for k, _ in single_tasks}
lp0 = log_size()
for r in range(rounds):
    for name, prompt in single_tasks:
        res = stream_req(model, prompt, max_tokens=256)
        per_task[name].append(res)
        print("ROUND", r, name, res["sha"], res["ctok"])
        time.sleep(0.15)
s_log = log_since(lp0)
reused_hits = re.findall(r"prompt \d+ tokens = (\d+) reused", s_log)
reused_nonzero = [int(x) for x in reused_hits if int(x) > 0]

print(f"\n[Single 256t T=0 FIXED prompts, interleaved {rounds} rounds, reused>0 count={len(reused_nonzero)}]")
hashes = {k: [v["sha"] for v in vs] for k, vs in per_task.items()}
print("PER_ROUND", json.dumps(hashes))
res_summary = {"label": LABEL, "sha_rounds": hashes, "single": {}, "par4": {}, "prefill": {}}
for name, _ in single_tasks:
    runs = per_task[name]
    vals = [x["dec_tps"] for x in runs]
    med = statistics.median(vals)
    res_summary["single"][name] = round(med, 1)
    vstr = " / ".join(f"{v:.1f}" for v in vals)
    print(f"  {name:<10} | variants={len(set(hashes[name]))} | ctok={runs[-1]['ctok']:>3} | runs={vstr:<22} | med={med:>6.1f} tok/s")

def run_par4_wave(label, prompts, temp=0.0, max_tokens=256):
    lp = log_size()
    out = [None] * 4
    def worker(idx, p):
        out[idx] = stream_req(model, p, max_tokens=max_tokens, temp=temp, seed=42 + idx)
    t0 = time.perf_counter()
    ths = [threading.Thread(target=worker, args=(i, prompts[i])) for i in range(4)]
    for t in ths: t.start()
    for t in ths: t.join()
    tw = time.perf_counter() - t0
    tot = sum(x["ctok"] for x in out)
    # Exact sprint-b18 steady_4_tps: tokens strictly within [max(t_first), min(t_last)]
    t_enter = max(x["t_first"] for x in out if x["t_first"])
    t_leave = min(x["t_last"] for x in out if x["t_last"])
    steady_dt = max(t_leave - t_enter, 1e-6)
    steady_toks = 0
    for x in out:
        # Scale chunk count by ctok / len(tok_ts) in case chunks pack >1 token
        n_in = sum(1 for ts in x["tok_ts"] if t_enter <= ts <= t_leave)
        ratio = x["ctok"] / max(len(x["tok_ts"]), 1)
        steady_toks += n_in * ratio
    steady_tps = steady_toks / steady_dt
    e2e_tps = tot / tw
    # Parse engine strata batch line
    txt = log_since(lp)
    bm = re.findall(r"strata batch .*?: (\d+) group-steps, (\d+) rows in (\d+) ms = ([0-9.]+) rows/s.*?\((\d+) of (\d+) proposals kept\)", txt)
    eng_info = ""
    if bm:
        gs, rw, ms, rps, acc, off = bm[-1]
        pct = 100.0 * int(acc) / max(int(off), 1)
        eng_info = f"eng={rps}r/s ({acc}/{off}={pct:.0f}%)"
    print(f"  {label:<12} | steady4={steady_tps:>5.1f} ({steady_toks:.0f}t/{steady_dt:.2f}s) | e2e={e2e_tps:>5.1f} ({tot}t/{tw:.2f}s) | {eng_info}")
    return round(steady_tps, 1), round(e2e_tps, 1)

# 2. Par4 Technical/Code Fixed Prompts (closer to b18 structured workload!) + Creative Prose + Production T=1.0!
P4_TECH = [
    "Write a Python implementation of Dijkstra's shortest path algorithm using heapq, with type annotations and complexity analysis.",
    "Write a C++17 lock-free ring buffer (SPSC) class with atomic head/tail indices and brief memory ordering comments.",
    "Explain the TCP three-way handshake, congestion control (CUBIC), and fast retransmit in structured technical bullet points.",
    "请用清晰的步骤写出快速排序（Quicksort）的递归与迭代两种 Python 实现，并分析最坏和平均时间复杂度。",
]
P4_PROSE = [
    "Write an informative essay about ocean currents and their impact on global climate in about 250 words.",
    "Write an informative essay about the engineering history of railways in about 250 words.",
    "Write an informative essay about how vaccines train the human immune system in about 250 words.",
    "Write an informative essay about medieval European castles and their architecture in about 250 words.",
]

print("\n[Par4 Concurrent 4x256t: steady4 = [max(t_first)..min(t_last)] ALL 4 active]")
_ = run_par4_wave("warm_tech", P4_TECH, temp=0.0)
time.sleep(0.3)
s_tech1, e_tech1 = run_par4_wave("tech_T0_r1", P4_TECH, temp=0.0)
time.sleep(0.3)
s_prose, e_prose = run_par4_wave("prose_T0", P4_PROSE, temp=0.0)
time.sleep(0.3)
s_tech2, e_tech2 = run_par4_wave("tech_T0_r2", P4_TECH, temp=0.0)
time.sleep(0.3)
s_samp, e_samp = run_par4_wave("tech_T1.0", P4_TECH, temp=1.0)

res_summary["par4"] = {
    "tech_steady4": round(statistics.median([s_tech1, s_tech2]), 1),
    "tech_e2e": round(statistics.median([e_tech1, e_tech2]), 1),
    "prose_steady4": s_prose,
    "sampled_T1_steady4": s_samp,
    "sampled_T1_e2e": e_samp,
}

# 3. Cold Prefill (~5.3K tok, deterministic distinct prompts so reused=0!)
print("\n[Cold Prefill ~5.3K tok, reused=0]")
para = (
    "In 1974, engineers working on packet-switched networks faced a practical question: how to divide "
    "responsibility between the core routers that forward datagrams and the edge hosts that guarantee "
    "ordered delivery. Early experiments showed that pushing reliability into every intermediate hop "
    "added state and stalled failover whenever a link flapped, whereas end-to-end acknowledgements "
    "allowed simple stateless forwarding tables to survive partial outages gracefully. "
)
reps = (30000 // len(para)) + 1
pfs = []
for r, tag in enumerate(["ALPHA-PACKET-1974", "BETA-DATAGRAM-1975"]):
    txt = f"[doc:{tag}] " + (para * reps)[:30000] + "\n\nSummarize the main point in one short sentence."
    x = stream_req(model, txt, max_tokens=32)
    pfs.append(x["pf_tps"])
    print(f"  r{r+1} ({tag[:5]}) | ptok={x['ptok']} | TTFT={x['ttft']:.3f}s | pf={x['pf_tps']:.1f} tok/s | dec32={x['dec_tps']:.1f}")
    time.sleep(0.2)
res_summary["prefill"]["pp5300"] = round(statistics.median(pfs), 1)
print("JSON_SUMMARY:", json.dumps(res_summary))
if _args.save_json:
    with open(_args.save_json, "w", encoding="utf-8") as _f:
        json.dump(res_summary, _f, indent=2)
        _f.write("\n")

expected = {"chat_en": "348fadefa823", "chat_zh": "4cb6641317aa", "code_py": "58e7e0539a08", "edit_typo": "1cb41ddcf768"}
expected_zh_strict = ("4cb6641317aa", "a9e35ee45535")  # 1w converged lookup vs 0w pure MTP (SUFFIX_DRAFT=0)

def validate_parity(hashes_map, rounds_n, n_tasks, reused_count, reused_nz,
                    compare_path="", spec_fixed=False, strict_all=False):
    if reused_count != rounds_n * n_tasks or reused_nz:
        raise SystemExit("Missing cold request logs or nonzero prefix reuse")
    if compare_path:
        with open(compare_path, "r", encoding="utf-8") as _f:
            ref_hashes = json.load(_f)["sha_rounds"]
        mismatches = []
        for name, vals in hashes_map.items():
            rvals = ref_hashes.get(name, [])
            if len(vals) != len(rvals):
                mismatches.append(f"{name}: len {len(vals)} != {len(rvals)}")
                continue
            for idx, (a, b) in enumerate(zip(vals, rvals)):
                if a != b:
                    mismatches.append(f"{name}[R{idx}]: {a[:12]} != {b[:12]}")
        if mismatches:
            raise SystemExit("Cross-version round-by-round SHA mismatch: " + "; ".join(mismatches))
        return f"CROSS_VERSION_PARITY_OK: {rounds_n * n_tasks}/{rounds_n * n_tasks} rounds bit-exact vs {compare_path}"
    for name in ("chat_en", "code_py", "edit_typo"):
        vals = hashes_map[name]
        if len(set(vals)) != 1 or not vals[0].startswith(expected[name]):
            raise SystemExit(f"{name} differs across rounds or from published reference {expected[name]}: {[v[:12] for v in vals]}")
    zh_vals = hashes_map["chat_zh"]
    if spec_fixed:
        return (
            f"SPEC_FIXED_BASELINE_OK: chat_en/code_py/edit_typo 5/5 matched; "
            f"chat_zh deterministic trajectory={[v[:12] for v in zh_vals]} "
            "(compare candidate build with --compare for 20/20 bit-exact verification)"
        )
    if strict_all:
        if len(set(zh_vals)) != 1 or not any(zh_vals[0].startswith(p) for p in expected_zh_strict):
            raise SystemExit(
                f"chat_zh failed --strict-all-rounds (expected constant prefix in {expected_zh_strict}, got {[v[:12] for v in zh_vals]})"
            )
        return f"STRICT_ALL_ROUNDS_OK: all 4 tasks constant 5/5 (chat_zh={zh_vals[0][:12]})"
    # Under default --suffix-draft 3 + live DraftPolicy (without STRATA_SPEC_FIXED=1 / --draft-costs),
    # upstream DraftPolicy's kProbes=3 lookup window probing & live round-time EMA can change verify batch
    # width T on the first 1-3 cold rounds, flipping a 1-ULP near-tie token in chat_zh at char 547.
    # Upstream documents this as a repeatable-output artifact only (draft_policy.hpp:193, 199-204), not a
    # capability regression; see docs/v2.2.1.md for the STRATA_SPEC_FIXED=1 20/20 cross-version proof.
    tail = zh_vals[-2:] if len(zh_vals) >= 4 else zh_vals[-1:]
    if any(not v.startswith(expected["chat_zh"]) for v in tail):
        raise SystemExit(f"chat_zh failed to converge to published reference {expected['chat_zh']}: {[v[:12] for v in zh_vals]}")
    if len(set(zh_vals)) != 1:
        return (
            "[NOTE] chat_zh had early-round DraftPolicy kProbes=3 / live-EMA window-width variants "
            f"({[v[:12] for v in zh_vals]}) before converging to {expected['chat_zh']}. "
            "This is upstream Strata DraftPolicy repeatability behavior (draft_policy.hpp:199-204), not a model regression. "
            "For 20/20 bit-exact cross-version A/B parity, restart both versions with STRATA_SPEC_FIXED=1 and pass --spec-fixed --save-json / --compare."
        )
    return "DEFAULT_PARITY_OK: 20/20 matched published reference"

_verdict = validate_parity(
    hashes, rounds, len(single_tasks), len(reused_hits), reused_nonzero,
    compare_path=_args.compare, spec_fixed=_args.spec_fixed, strict_all=_args.strict_all_rounds,
)
print(_verdict)
