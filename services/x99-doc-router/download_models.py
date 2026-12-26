#!/usr/bin/env python3
"""Download and SHA-256 verify all 8 Apache-2.0 ONNX models listed in MANIFEST.json for x99-doc-router."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import urllib.request


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(131072), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url: str, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "x99-doc-router-setup/2.2.5"})
    with urllib.request.urlopen(req, timeout=300) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=131072)
    tmp.replace(dst)


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch and SHA-256 verify offline ONNX models for x99-doc-router.")
    ap.add_argument("--manifest", required=True, help="Path to MANIFEST.json")
    ap.add_argument("--dest", required=True, help="Destination model root (e.g. $HOME/strata-data/models/doc-router)")
    ap.add_argument("--verify-only", action="store_true", help="Do not download; only verify local files against SHA-256")
    args = ap.parse_args()

    manifest_src = Path(args.manifest).resolve()
    dest = Path(args.dest).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(manifest_src.read_text(encoding="utf-8"))
    models = manifest.get("models") or {}
    if not models:
        print("ERROR: MANIFEST.json contains no models.", file=sys.stderr)
        return 2

    for rel, meta in models.items():
        target = dest / rel
        expected_sha = meta["sha256"]
        expected_size = int(meta["size"])
        if target.is_file() and target.stat().st_size == expected_size and sha256_file(target) == expected_sha:
            print(f"  [OK] {rel} ({expected_size:,} B, cached)")
            continue
        if args.verify_only:
            print(f"  [FAIL] Missing or mismatched offline model: {target}", file=sys.stderr)
            return 1
        url = meta["source"]
        print(f"  [GET] {rel} ({expected_size:,} B) <- {url}", flush=True)
        download_file(url, target)
        got_size = target.stat().st_size
        got_sha = sha256_file(target)
        if got_size != expected_size or got_sha != expected_sha:
            target.unlink(missing_ok=True)
            print(
                f"  [FAIL] Checksum mismatch for {rel}: size={got_size}/{expected_size}, sha256={got_sha}/{expected_sha}",
                file=sys.stderr,
            )
            return 1
        print(f"  [OK] {rel} verified ({got_sha[:16]}...)")

    dest_manifest = dest / "MANIFEST.json"
    if manifest_src != dest_manifest:
        shutil.copy2(manifest_src, dest_manifest)
    print(f"All {len(models)} ONNX models verified in {dest} ({manifest.get('total_bytes', 0) / 1048576:.2f} MiB).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
