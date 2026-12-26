"""Opt-in live 350K SSD round trip. Use a quiet, freshly started 14 GiB Par4 instance."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import concurrent.futures
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time
import urllib.request

DATA = Path(os.environ.get("DATA_DIR", str(Path.home() / "strata-data")))
LOG = DATA / "strata-q4lite-par4-512k.log"
URL = "http://127.0.0.1:8080"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MODEL = "qwen4-35b-a3b"

# Empirical 2-stage q4_lite snapshot footprint (~4,632 MiB at 350,063 tokens -> 13.23 MiB / 1K tok)
MIB_PER_1K_TOKENS = 13.23
DEFAULT_SPILL_WRITE_MBS = 150
MIN_SPILL_WAIT_S = 45.0
MAX_SPILL_WAIT_S = 180.0
SPILL_WAIT_SAFETY_FACTOR = 2.5


def resolve_spill_write_mbs(
    cli_write_mbs: int | None = None,
    env: Mapping[str, str] | None = None,
    profile_path: Path | None = None,
    data_dir: Path | None = None,
) -> int:
    """Resolve effective background SSD spill write cap in MiB/s (0 = unthrottled).
    Precedence: --write-mbs CLI > STRATA_SPILL_WRITE_MBS env > active profile SPILL_WRITE_MBS > 150 MiB/s default.
    """
    if cli_write_mbs is not None:
        return max(0, int(cli_write_mbs))

    env_map = os.environ if env is None else env
    raw_env = (env_map.get("STRATA_SPILL_WRITE_MBS") or "").strip()
    if raw_env:
        try:
            val = int(raw_env)
            if val >= 0:
                return val
        except ValueError:
            pass

    candidates: list[Path] = []
    if profile_path is not None:
        candidates.append(profile_path)
    else:
        candidates.append(Path(__file__).resolve().parent.parent / "profiles/q4lite-par4-512k.env")
        droot = DATA if data_dir is None else data_dir
        for rel_name in ("x99-p18-q4lite-v2.2.4",):
            candidates.append(droot / "releases" / rel_name / "profiles/q4lite-par4-512k.env")

    for p in candidates:
        if p.is_file():
            m = re.search(
                r'^\s*SPILL_WRITE_MBS\s*=\s*"?(?:\$\{[^}:]+:-)?(\d+)\}?"?',
                p.read_text(errors="replace"),
                re.M,
            )
            if m:
                return int(m.group(1))

    return DEFAULT_SPILL_WRITE_MBS


def compute_spill_wait_timeout_s(
    target_tokens: int,
    write_mbs: int,
    safety_factor: float = SPILL_WAIT_SAFETY_FACTOR,
    min_wait_s: float = MIN_SPILL_WAIT_S,
    max_wait_s: float = MAX_SPILL_WAIT_S,
    mib_per_1k_tokens: float = MIB_PER_1K_TOKENS,
) -> float:
    """Compute wait deadline (seconds) for an in-flight target spill to finish writing to SSD."""
    if write_mbs <= 0:
        return float(min_wait_s)
    est_mib = (max(int(target_tokens), 1) / 1000.0) * float(mib_per_1k_tokens)
    est_write_s = est_mib / float(write_mbs)
    deadline = est_write_s * float(safety_factor)
    return round(max(float(min_wait_s), min(float(max_wait_s), deadline)), 1)


def find_written_target(log_slice: str, target_tokens: int) -> int | None:
    """Return spilled token count once Strata logs completion of writing the target snapshot to SSD."""
    for match in re.finditer(r"cache: spilled (\d+) tokens .*?to the SSD tier", log_slice):
        toks = int(match.group(1))
        if target_tokens <= toks <= target_tokens + 16:
            return toks
    return None


def latest_long_spilled(log_slice: str) -> int:
    """Return the latest cumulative long_spilled counter observed in the log slice."""
    last = 0
    for match in re.finditer(r"\blong_spilled=(\d+)", log_slice):
        last = int(match.group(1))
    return last


def detect_spill_started(
    log_slice: str,
    target_tokens: int | None = None,
    base_long_spilled: int = 0,
) -> bool:
    """Detect whether Strata has queued or started an in-flight background SSD spill.
    Matches exact engine/src/program/generate.cpp log lines:
      - 'conversation cache: tiered cleanup during park: ... +long_spilled=<N>'
      - 'conversation cache: parked <T> tokens ... evictions=<E> ... long_spilled=<N>'
      - 'conversation cache: direct-spilled <T> tokens ... async)'
      - 'conversation cache: evicted <N> parked conversation...'
      - or already completed ('cache: spilled <T> tokens ... to the SSD tier').
    """
    if target_tokens is not None and find_written_target(log_slice, target_tokens) is not None:
        return True
    if re.search(r"conversation cache: tiered cleanup during park:[^\n]*\+long_spilled=([1-9]\d*)", log_slice):
        return True
    for m in re.finditer(
        r"conversation cache: parked \d+ tokens[^\n]*\bevictions=([1-9]\d*)[^\n]*\blong_spilled=(\d+)",
        log_slice,
    ):
        if int(m.group(2)) > base_long_spilled:
            return True
    for m in re.finditer(r"conversation cache: direct-spilled (\d+) tokens[^\n]*,\s*async\)", log_slice):
        toks = int(m.group(1))
        if target_tokens is None or target_tokens <= toks <= target_tokens + 16:
            return True
    if re.search(r"conversation cache: evicted ([1-9]\d*) parked conversation", log_slice):
        return True
    return False


def wait_for_spill_completion(
    read_log_fn: Callable[[], str],
    target_tokens: int,
    deadline_s: float,
    base_long_spilled: int = 0,
    settle_s: float = 0.0,
    poll_interval_s: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[int | None, bool]:
    """Wait independently for an in-flight SSD spill write to complete before issuing more pressure.
    Returns (written_tokens_or_None, spill_started_flag).
    """
    t_enter = monotonic_fn()
    in_flight_since: float | None = None

    while True:
        txt = read_log_fn()
        written_tok = find_written_target(txt, target_tokens)
        if written_tok is not None:
            return written_tok, True

        started = detect_spill_started(txt, target_tokens=target_tokens, base_long_spilled=base_long_spilled)
        now = monotonic_fn()
        if started and in_flight_since is None:
            in_flight_since = now

        if in_flight_since is not None:
            if now - in_flight_since >= deadline_s:
                return None, True
        else:
            if settle_s <= 0.0 or (now - t_enter) >= settle_s:
                return None, False

        sleep_fn(poll_interval_s)


def available():
    return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024


def ask(messages, limit=16, checkpoint=True):
    payload = dict(model=MODEL, messages=messages, temperature=0, max_tokens=limit,
                   reasoning_effort="none", strata_checkpoint=checkpoint, stream=False)
    request = urllib.request.Request(URL + "/v1/chat/completions", json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
    start = time.monotonic()
    with HTTP.open(request, timeout=1800) as r:
        obj = json.load(r)
    return obj["usage"]["prompt_tokens"], obj["choices"][0]["message"], time.monotonic() - start


def user(text):
    return {"role": "user", "content": text}


def since(pos):
    with LOG.open("rb") as f:
        f.seek(pos)
        return f.read().decode(errors="replace")


def drain():
    # Force four distinct slot admissions. No long prompt is duplicated here.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(ask, [user(secrets.token_hex(8) + " Count from 1 to 80.")], 96)
                   for _ in range(4)]
        for future in futures:
            future.result()


def main(argv: list[str] | None = None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run", action="store_true", required=True, help="use all four slots and evict cached sessions")
    ap.add_argument("--write-mbs", type=int, default=None,
                    help="Override expected STRATA_SPILL_WRITE_MBS (MiB/s; 0 = unthrottled)")
    args = ap.parse_args(argv)
    if not __debug__:
        raise RuntimeError("Assertions required")
    with HTTP.open(URL + "/health", timeout=5) as r:
        health = json.load(r)
    assert health["model"] == MODEL and health["max_context"] == 524288
    assert shutil.disk_usage(DATA).free > 38 * 1024**3
    nonce = secrets.token_hex(7)
    key = "ORBIT-" + str(secrets.randbelow(900000) + 100000)

    def prompt(i, n):
        start = f"Record {i} {nonce}. Remember this exact codeword: {key if i == 0 else 'OTHER'}."
        block = "\n".join(
            f"Row {j:06d}: The scheduled local archive check reached page {(j*217)%999999:06d} and completed normally."
            for j in range(n)
        )
        return user(start + "\n" + block + "\nReply with exactly ACK.")

    size = ask([prompt(9, 500)], 1, False)[0] - ask([prompt(9, 100)], 1, False)[0]
    assert size > 0
    pos = LOG.stat().st_size
    a = prompt(0, round(350000 * 400 / size))
    count, answer, elapsed = ask([a])
    write_mbs = resolve_spill_write_mbs(args.write_mbs)
    wait_deadline_s = compute_spill_wait_timeout_s(count, write_mbs)
    print(
        f"target={count}, prefill+answer={elapsed:.2f}s, available={available()} MiB, "
        f"spill_write_mbs={write_mbs} ({'unthrottled' if write_mbs == 0 else 'paced'}), "
        f"spill_wait_deadline={wait_deadline_s:.1f}s",
        flush=True,
    )
    assert 340000 <= count <= 360000

    drain()
    base_long_spilled = latest_long_spilled(since(pos))
    target: int | None = find_written_target(since(pos), count)

    for i in range(1, 7):
        if target is not None:
            break
        assert available() > 3200, "Insufficient RAM for another pressure request"
        n, _, elapsed = ask([prompt(i, round(215000 * 400 / size))])
        drain()
        print(f"pressure {i}: {n} tokens, {elapsed:.1f}s, available={available()} MiB", flush=True)
        target, started = wait_for_spill_completion(
            lambda: since(pos),
            target_tokens=count,
            deadline_s=wait_deadline_s,
            base_long_spilled=base_long_spilled,
            settle_s=10.0 if i >= 3 else 0.0,
        )
        if target is not None:
            break
        if started:
            print(
                f"in-flight target spill did not finish within {wait_deadline_s:.1f}s "
                f"(rate={write_mbs} MiB/s); stopping pressure loop",
                flush=True,
            )
            break

    if target is None:
        target = find_written_target(since(pos), count)
    assert target, f"No completed write for the target within {wait_deadline_s:.1f}s (write_mbs={write_mbs})"
    ask([user("Flush completed writes " + nonce)], 4)
    pos = LOG.stat().st_size
    print(f"read target={target}, available={available()} MiB", flush=True)
    _, result, elapsed = ask([a, {"role": "assistant", "content": answer["content"]},
                              user("Return the exact codeword from the first line, nothing else.")], 32)
    trace = since(pos)
    for line in trace.splitlines():
        if "SSD" in line or "reused +" in line:
            print(line)
    assert not re.search(rf"took {target} tokens .*still in RAM", trace)
    assert re.search(rf"cache: read {target} tokens .*back from the SSD tier", trace)
    assert re.search(rf"prompt \d+ tokens = {target} reused", trace)
    assert key in result["content"], result
    print(f"SSD_ROUND_TRIP_OK restored={target}, recall={elapsed:.2f}s")


if __name__ == "__main__":
    main()
