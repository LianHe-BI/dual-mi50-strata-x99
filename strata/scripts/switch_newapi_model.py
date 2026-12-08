#!/usr/bin/env python3
"""Safe New API Channel #1 switcher (with automatic SQLite backup & rollback) for dual-MI50 X99 hosts.
Usage:
  python3 switch_newapi_model.py --status
  python3 switch_newapi_model.py --to-35b
  python3 switch_newapi_model.py --to-qfn
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import json
import os
import shutil
import sqlite3
import subprocess
import sys

DB = Path(os.environ.get("NEWAPI_DB", str(Path.home() / "services/new-api/data/one-api.db")))
BACKUP_DIR = Path(os.environ.get("DATA_DIR", str(Path.home() / "strata-data"))) / "backups"


def show_channels(db: Path) -> None:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    print("channels:")
    for row in con.execute("SELECT id, name, type, status, models, base_url, model_mapping FROM channels ORDER BY id"):
        print(" ", row)
    print("abilities:")
    for row in con.execute("SELECT \"group\", model, channel_id, enabled, priority, weight FROM abilities ORDER BY channel_id, model"):
        print(" ", row)
    print("options (SystemName / ModelPrice):")
    for row in con.execute("SELECT key, value FROM options WHERE key IN ('SystemName', 'ModelPrice') ORDER BY key"):
        print(" ", row)
    con.close()


def switch_channel(target: str) -> None:
    assert DB.exists(), f"Missing {DB}"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = BACKUP_DIR / f"one-api.db.bak.{ts}.pre-{target}"

    # Stop new-api cleanly before modifying SQLite to avoid WAL/cache races
    subprocess.run(["sudo", "systemctl", "stop", "new-api"], check=True)
    try:
        shutil.copy2(DB, bak)
        for ext in ("-wal", "-shm"):
            side = Path(str(DB) + ext)
            if side.exists():
                shutil.copy2(side, Path(str(bak) + ext))
        print(f"[OK] Backed up DB to {bak}")

        if target == "35b":
            new_name, new_models, sys_name = "x99-Strata-Qwen4-35B-A3B", "qwen4-35b-a3b", "x99 Local AI (Qwen4-35B)"
        elif target == "qfn":
            new_name, new_models, sys_name = "x99-Strata-Qwen3.8", "qwen3.8-flash-next", "x99 Local AI (Qwen3.8)"
        else:
            raise ValueError(target)

        con = sqlite3.connect(DB)
        cur = con.execute(
            "UPDATE channels SET name = ?, models = ? WHERE id = 1",
            (new_name, new_models),
        )
        assert cur.rowcount == 1, f"Expected 1 channel updated, got {cur.rowcount}"

        # CRITICAL: New API routes requests via the `abilities` table, not just `channels.models`.
        cur_ab = con.execute(
            "UPDATE abilities SET model = ? WHERE channel_id = 1",
            (new_models,),
        )
        assert cur_ab.rowcount >= 1, f"Expected >=1 ability updated, got {cur_ab.rowcount}"

        # Keep SystemName accurate and ensure both local models have 0 price (no quota burn).
        con.execute("UPDATE options SET value = ? WHERE key = 'SystemName'", (sys_name,))
        row_mp = con.execute("SELECT value FROM options WHERE key = 'ModelPrice'").fetchone()
        mp = json.loads(row_mp[0]) if (row_mp and row_mp[0]) else {}
        mp["qwen3.8-flash-next"] = 0
        mp["qwen4-35b-a3b"] = 0
        con.execute(
            "INSERT INTO options (key, value) VALUES ('ModelPrice', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(mp, separators=(",", ":")),),
        )

        con.commit()
        con.close()
        print(f"[OK] Updated Channel #1 + abilities + options -> name={new_name!r}, model={new_models!r}, SystemName={sys_name!r}")
    finally:
        subprocess.run(["sudo", "systemctl", "start", "new-api"], check=True)

    show_channels(DB)


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--to-35b", action="store_true")
    g.add_argument("--to-qfn", action="store_true")
    args = ap.parse_args()
    if args.status:
        show_channels(DB)
    elif args.to_35b:
        switch_channel("35b")
    elif args.to_qfn:
        switch_channel("qfn")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
