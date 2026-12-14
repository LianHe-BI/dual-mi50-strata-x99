import base64, hashlib, json, os, re, statistics, subprocess, sys, time, urllib.request, uuid

urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
URL = "http://127.0.0.1:8080/v1/chat/completions"
MODELS_URL = "http://127.0.0.1:8080/v1/models"

cfg = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
LABEL = cfg["label"]
LOG_PATH = cfg["log"]
RUNS_64K = cfg["runs"]
SKIP_5K = cfg["skip_5k"]
UNIQUE = cfg["unique"]
TARGET_CHARS = cfg["target_chars"]

if not os.path.exists(LOG_PATH):
    raise FileNotFoundError(LOG_PATH)

def get_json(url):
    with urllib.request.urlopen(url, timeout=15) as r:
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

def stream_req(model, prompt, max_tokens=32, temp=0.0):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temp,
        "top_p": 0.95,
        "top_k": 20,
        "seed": 42,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "reasoning_effort": "none",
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
    with urllib.request.urlopen(req, timeout=600) as resp:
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
        "text": full_text,
        "sha": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
    }

def parse_eng_prefill(txt):
    # Match lines like:
    # prompt 62410 tokens = 0 reused + 62410 read in 22123 ms = 2821.0 tok/s
    # or strata generate / prefill log formats
    m = re.findall(r"prompt\s+(\d+)\s+tokens\s*=\s*(\d+)\s+reused\s*\+\s*(\d+)\s+read.*?(?:in\s+([0-9.]+)\s*(ms|s))?.*?(?:=\s*([0-9.]+)\s*tok/s)?", txt)
    # Also find any line containing "prefill" or "prompt" with ms and tok/s
    raw_lines = [l for l in txt.splitlines() if ("prompt " in l and "reused" in l) or ("prefill" in l.lower() and ("ms" in l or "tok/s" in l)) or ("host group" in l.lower()) or ("qsa sel" in l.lower()) or ("timing" in l.lower())]
    return m, raw_lines

PARAS = [
    "Telemetry packet routing across multi-rack storage clusters relies on deterministic flow hashing so sequential write streams stay pinned to the same NVMe namespace while metadata heartbeats travel over a low-latency control lane. Engineers calibrate queue depths carefully because oversubscribed submission rings inflate tail latency even when aggregate bandwidth remains below seventy percent.",
    "Thermal management in dual-accelerator workstations depends heavily on unobstructed intake airflow and consistent thermal interface contact across both the primary compute die and surrounding high-bandwidth memory stacks. During sustained dense matrix multiplications, junction temperatures climb rapidly over the first ten seconds before stabilizing at the heatsink equilibrium curve.",
    "Modern compiler backends for graphics architectures balance vector register allocation against wave occupancy so memory latency from cache misses can be hidden by issuing arithmetic instructions from sibling wavefronts. When a loop hoists too many global fetches simultaneously without respecting register granularity boundaries, register spilling into scratch memory erases every latency-hiding benefit.",
    "Historical railway engineering transitioned from rigid wrought-iron bridges to riveted steel trusses after metallurgists quantified fatigue limits under cyclic axle loads. Standardized track gauges enabled continental freight networks to exchange rolling stock seamlessly across regional boundaries without expensive transshipment yards.",
    "Deep-sea thermohaline circulation transports immense quantities of heat from equatorial basins toward polar latitudes, where surface cooling and brine rejection during sea-ice formation create dense water masses that sink along continental slopes. Long-term oceanographic moorings record salinity, pressure, and dissolved oxygen across abyssal plains.",
    "Packet-switched networks separate stateless forwarding inside core routers from ordered retransmission and congestion control at edge endpoints. When an intermediate optical link experiences transient bit errors or flaps unexpectedly, distributed routing protocols converge around the fault without dropping established transport sessions.",
    "In numerical linear algebra, blocked tiled matrix multiplication exploits on-chip shared memory and register files to turn memory-bandwidth-bound outer products into compute-bound inner loops. Swizzling the workgroup launch order keeps concurrent thread blocks focused on a small subset of weight tiles that fit cleanly inside the shared L2 cache.",
    "Archival library cataloging evolved from handwritten ledger indices to hierarchical classification trees capable of cross-referencing manuscripts by author, provenance, language, and conservation status. Periodic audits reconcile physical shelf holdings against digital inventory manifests to detect misfiled volumes early.",
]

def build_64k_prompt(doc_id, needle_code, record_num, target_chars):
    nonce = f" nonce={uuid.uuid4().hex[:8]}" if UNIQUE else ""
    header = (
        f"[DOCUMENT:{doc_id}{nonce}]\n"
        f"The following is a structured engineering and scientific archive containing numbered entries.\n"
        f"Read carefully and answer the final question accurately.\n\n"
    )
    chunks = [header]
    cur_len = len(header)
    needle_inserted = False
    needle_pos_target = int(target_chars * 0.55)
    sec = 1
    while cur_len < target_chars:
        if not needle_inserted and cur_len >= needle_pos_target:
            nline = (
                f"\n[ARCHIVE RECORD #{record_num:04d}] "
                f"Priority Engineering Note: The secret orbital telemetry verification code for Project Helios is "
                f"{needle_code}. Always verify this exact token when validating ground-station logs.\n\n"
            )
            chunks.append(nline)
            cur_len += len(nline)
            needle_inserted = True
            continue
        p = PARAS[(sec + sum(ord(c) for c in doc_id)) % len(PARAS)]
        entry = f"Section {sec:04d} (Ref-{doc_id[:4]}-{sec:04d}): {p}\n"
        chunks.append(entry)
        cur_len += len(entry)
        sec += 1
    footer = (
        "\nEnd of archive.\n"
        "Question: What is the exact Project Helios verification code and archive record number? "
        "Reply ONLY in the format: CODE (#NNNN)"
    )
    chunks.append(footer)
    return "".join(chunks)

model = get_json(MODELS_URL)["data"][0]["id"]
t_start = get_gpu_temps()
print(f"=== PREFILL-64K BENCH [{LABEL}] model={model} temps={t_start} unique={UNIQUE} ===")

# Warmup (>512 tokens so lazy prefill dense-MMQ / rp buffers allocate outside timed runs)
_ = stream_req(model, "Warmup: " + ("The quick brown fox jumps over the lazy dog. " * 70) + "Reply OK.", max_tokens=4)

summary = {"label": LABEL, "temps_start": t_start, "pp5300": {}, "pp64k": []}

if not SKIP_5K:
    print("\n[Cold Prefill ~5.3K tok, reused=0]")
    para5k = (
        "In 1974, engineers working on packet-switched networks faced a practical question: how to divide "
        "responsibility between the core routers that forward datagrams and the edge hosts that guarantee "
        "ordered delivery. Early experiments showed that pushing reliability into every intermediate hop "
        "added state and stalled failover whenever a link flapped, whereas end-to-end acknowledgements "
        "allowed simple stateless forwarding tables to survive partial outages gracefully. "
    )
    reps = (30000 // len(para5k)) + 1
    pfs = []
    eng_pfs = []
    for r, tag in enumerate(["ALPHA-PACKET-1974", "BETA-DATAGRAM-1975"]):
        nonce = f"-{uuid.uuid4().hex[:6]}" if UNIQUE else ""
        txt = f"[doc:{tag}{nonce}] " + (para5k * reps)[:30000] + "\n\nSummarize the main point in one short sentence."
        lp = log_size()
        x = stream_req(model, txt, max_tokens=32)
        lg = log_since(lp)
        reused = -1
        m_re = re.findall(r"prompt\s+(\d+)\s+tokens\s*=\s*(\d+)\s+reused", lg)
        if m_re:
            reused = int(m_re[-1][1])
        m_eng = re.findall(r"(\d+)\s+read\s+in\s+(\d+(?:\.\d+)?)\s*ms\s*\(([0-9.]+)\s*tok/s\)", lg)
        eng_s = ""
        if m_eng:
            eng_pfs.append(float(m_eng[-1][2]))
            eng_s = f" | eng={m_eng[-1][2]} tok/s ({m_eng[-1][1]} ms)"
        pfs.append(x["pf_tps"])
        print(f"  5k r{r+1} ({tag[:5]}) | ptok={x['ptok']} | reused={reused} | TTFT={x['ttft']:.3f}s | pf={x['pf_tps']:.1f} tok/s{eng_s} | sha={x['sha']}")
        time.sleep(0.3)
    summary["pp5300"] = {
        "ttft_tps_med": round(statistics.median(pfs), 1),
        "ttft_tps_runs": [round(v, 1) for v in pfs],
        "eng_tps_med": round(statistics.median(eng_pfs), 1) if eng_pfs else None,
    }

print(f"\n[Cold Prefill ~64K tok + Needle Recall, runs={RUNS_64K}]")
docs = [
    ("W5-HELIOS-ALPHA", "HELIOS-9472-KRONOS-381", 714),
    ("W5-SELENE-BETA",  "SELENE-5184-ORION-629",  829),
]
for i in range(RUNS_64K):
    doc_id, needle, rec = docs[i % len(docs)]
    prompt = build_64k_prompt(doc_id, needle, rec, TARGET_CHARS)
    lp = log_size()
    x = stream_req(model, prompt, max_tokens=32, temp=0.0)
    lg = log_since(lp)
    reused = -1
    eng_ms = None
    eng_tps = None
    m_re = re.findall(r"prompt\s+(\d+)\s+tokens\s*=\s*(\d+)\s+reused\s*\+\s*(\d+)\s+read", lg)
    if m_re:
        reused = int(m_re[-1][1])
    # Parse engine prefill timing line (check multiple formats in log)
    m_rate = re.findall(r"prompt\s+\d+\s+tokens\s*=\s*\d+\s+reused\s*\+\s*\d+\s+read\s+in\s+(\d+(?:\.\d+)?)\s*ms\s*\(([0-9.]+)\s*tok/s\)", lg)
    if not m_rate:
        m_rate = re.findall(r"prefill.*?(\d+(?:\.\d+)?)\s*ms.*?([0-9.]+)\s*tok/s", lg, re.IGNORECASE)
    if m_rate:
        eng_ms = float(m_rate[-1][0])
        eng_tps = float(m_rate[-1][1])

    needle_ok = (needle in x["text"]) and (str(rec) in x["text"])
    rec_info = {
        "doc": doc_id,
        "ptok": x["ptok"],
        "reused": reused,
        "ttft_s": round(x["ttft"], 3),
        "ttft_tps": round(x["pf_tps"], 1),
        "eng_ms": eng_ms,
        "eng_tps": eng_tps,
        "dec_tps": round(x["dec_tps"], 1),
        "needle_ok": needle_ok,
        "sha": x["sha"],
        "reply": x["text"].strip(),
    }
    summary["pp64k"].append(rec_info)
    print(f"  64k r{i+1} ({doc_id}) | ptok={x['ptok']} | reused={reused} | TTFT={x['ttft']:.3f}s | ttft_pf={x['pf_tps']:.1f} tok/s | eng_ms={eng_ms} | eng_pf={eng_tps} | needle_ok={needle_ok} | sha={x['sha']}")
    print(f"    reply: {x['text'].strip()!r}")
    # Print any prompt/prefill timing lines from the log for visibility
    timing_lines = [l.strip() for l in lg.splitlines() if any(k in l.lower() for k in ("prompt ", "prefill", "host group", "qsa sel", "gdn", "hc read", "moe", "state_hash", "phase", "timing", "strata prefill"))]
    if timing_lines:
        print("    [engine log extract]:")
        for tl in timing_lines[-60:]:
            print("     ", tl)
    time.sleep(0.5)

summary["temps_end"] = get_gpu_temps()
print("\nJSON_PREFILL64K:", json.dumps(summary))
