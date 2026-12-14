"""Opt-in live 350K SSD round trip. Use a quiet, freshly started 14 GiB Par4 instance."""
import argparse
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


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run", action="store_true", required=True, help="use all four slots and evict cached sessions")
    ap.parse_args()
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
        block = "\n".join(f"Row {j:06d}: The scheduled local archive check reached page {(j*217)%999999:06d} and completed normally." for j in range(n))
        return user(start + "\n" + block + "\nReply with exactly ACK.")
    size = ask([prompt(9, 500)], 1, False)[0] - ask([prompt(9, 100)], 1, False)[0]
    assert size > 0
    pos = LOG.stat().st_size
    a = prompt(0, round(350000 * 400 / size))
    count, answer, elapsed = ask([a])
    print(f"target={count}, prefill+answer={elapsed:.2f}s, available={available()} MiB", flush=True)
    assert 340000 <= count <= 360000
    def written():
        for match in re.finditer(r"cache: spilled (\d+) tokens .*?to the SSD tier", since(pos)):
            if count <= int(match[1]) <= count + 16:
                return int(match[1])
        return None
    drain()
    for i in range(1, 7):
        if written():
            break
        assert available() > 3200, "Insufficient RAM for another pressure request"
        n, _, elapsed = ask([prompt(i, round(215000 * 400 / size))])
        drain()
        print(f"pressure {i}: {n} tokens, {elapsed:.1f}s, available={available()} MiB", flush=True)
        if i >= 3:
            for _ in range(25):
                if written():
                    break
                time.sleep(1)
    target = written()
    assert target, "No completed write for the target"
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
