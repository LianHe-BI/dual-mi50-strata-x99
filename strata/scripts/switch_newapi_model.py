#!/usr/bin/env python3
"""Safe New API Strata channel switcher (with automatic SQLite backup & rollback) for dual-MI50 X99 hosts.
Usage:
  python3 switch_newapi_model.py --status
  python3 switch_newapi_model.py --to-35b [--channel-id N] [--no-restart] [--force]
  python3 switch_newapi_model.py --to-qfn [--channel-id N] [--no-restart] [--force]
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import json
import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import urlparse


def _default_user_home() -> Path:
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    if sudo_user and sudo_user != "root":
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            pass
    return Path.home()


def _resolve_default_data_dir() -> Path:
    if os.environ.get("DATA_DIR", "").strip():
        return Path(os.environ["DATA_DIR"].strip())
    here = Path(__file__).resolve()
    # When invoked from <DATA_DIR>/releases/<release>/scripts/switch_newapi_model.py
    if len(here.parents) >= 4 and here.parents[2].name == "releases":
        return here.parents[3]
    return _default_user_home() / "strata-data"


DB = Path(os.environ.get("NEWAPI_DB", str(_default_user_home() / "services/new-api/data/one-api.db")))
BACKUP_DIR = _resolve_default_data_dir() / "backups"
LOCAL_STRATA_MODELS = {"qwen4-35b-a3b", "qwen3.8-flash-next"}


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


def _is_local_strata_url(base_url: str | None) -> bool:
    if not base_url:
        return False
    raw = base_url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"} and port == 8080


def resolve_channel_id(con: sqlite3.Connection, explicit_id: int | None) -> int:
    if explicit_id is not None:
        row = con.execute("SELECT id FROM channels WHERE id = ?", (explicit_id,)).fetchone()
        if not row:
            raise SystemExit(f"ERROR: channel id={explicit_id} not found in {DB}")
        return int(row[0])

    all_rows = con.execute("SELECT id, name, base_url FROM channels ORDER BY id").fetchall()
    matches = [r for r in all_rows if _is_local_strata_url(r[2])]
    if len(matches) == 1:
        return int(matches[0][0])
    if len(matches) > 1:
        raise SystemExit(
            f"ERROR: multiple local :8080 channels found ({matches}); pass --channel-id <ID> explicitly."
        )
    raise SystemExit(
        f"ERROR: no local 127.0.0.1:8080 / localhost:8080 channel found (existing channels: {all_rows}); "
        "pass --channel-id <ID> explicitly."
    )


def ensure_dedicated_strata_channel(con: sqlite3.Connection, channel_id: int, force: bool) -> None:
    if force:
        return
    ch_row = con.execute("SELECT models FROM channels WHERE id = ?", (channel_id,)).fetchone()
    existing: set[str] = set()
    if ch_row and ch_row[0]:
        existing |= {m.strip() for m in str(ch_row[0]).split(",") if m.strip()}
    for (mdl,) in con.execute("SELECT model FROM abilities WHERE channel_id = ?", (channel_id,)):
        if mdl and str(mdl).strip():
            existing.add(str(mdl).strip())
    foreign = sorted(existing - LOCAL_STRATA_MODELS)
    if foreign:
        raise SystemExit(
            f"ERROR: Channel #{channel_id} contains non-Strata models {foreign}. "
            "This script manages a dedicated local Strata channel and replaces the channel's model list. "
            "Use a dedicated channel or re-run with --force to replace it."
        )


def sync_channel_abilities(con: sqlite3.Connection, channel_id: int, new_model: str) -> int:
    rows = con.execute(
        'SELECT "group", model FROM abilities WHERE channel_id = ? ORDER BY "group", model',
        (channel_id,),
    ).fetchall()
    assert rows, f"Expected >=1 ability row for channel_id={channel_id}, got 0"
    by_group: dict[str, list[str]] = {}
    for grp, mdl in rows:
        by_group.setdefault(grp, []).append(mdl)

    updated = 0
    for grp, models in by_group.items():
        keep_model = new_model if new_model in models else models[0]
        for old_model in models:
            if old_model != keep_model:
                con.execute(
                    'DELETE FROM abilities WHERE "group" = ? AND model = ? AND channel_id = ?',
                    (grp, old_model, channel_id),
                )
        if keep_model != new_model:
            cur = con.execute(
                'UPDATE abilities SET model = ? WHERE "group" = ? AND model = ? AND channel_id = ?',
                (new_model, grp, keep_model, channel_id),
            )
            updated += cur.rowcount
        else:
            updated += 1
    return updated


def switch_channel(target: str, explicit_id: int | None = None, restart_service: bool = True, force: bool = False) -> None:
    assert DB.exists(), f"Missing {DB}"
    # Preflight channel lookup & safety check before stopping new-api so invalid flags fail without downtime
    ro_con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        channel_id = resolve_channel_id(ro_con, explicit_id)
        ensure_dedicated_strata_channel(ro_con, channel_id, force=force)
    finally:
        ro_con.close()

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = BACKUP_DIR / f"one-api.db.bak.{ts}.pre-{target}"

    # Stop new-api cleanly before modifying SQLite to avoid WAL/cache races
    if restart_service:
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
        try:
            channel_id = resolve_channel_id(con, explicit_id)
            ensure_dedicated_strata_channel(con, channel_id, force=force)
            cur = con.execute(
                "UPDATE channels SET name = ?, models = ? WHERE id = ?",
                (new_name, new_models, channel_id),
            )
            assert cur.rowcount == 1, f"Expected 1 channel updated, got {cur.rowcount}"

            # CRITICAL: New API routes requests via the `abilities` table, not just `channels.models`.
            ab_updated = sync_channel_abilities(con, channel_id, new_models)
            assert ab_updated >= 1, f"Expected >=1 ability updated, got {ab_updated}"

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
        finally:
            con.close()
        print(
            f"[OK] Updated Channel #{channel_id} + abilities + options -> "
            f"name={new_name!r}, model={new_models!r}, SystemName={sys_name!r}"
        )
    finally:
        if restart_service:
            subprocess.run(["sudo", "systemctl", "start", "new-api"], check=True)

    show_channels(DB)


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--to-35b", action="store_true")
    g.add_argument("--to-qfn", action="store_true")
    ap.add_argument("--channel-id", type=int, default=None, help="Override target channel ID (auto-detected via exact :8080 URL by default)")
    ap.add_argument("--no-restart", action="store_true", help="Skip sudo systemctl stop/start new-api (use only when new-api is already stopped)")
    ap.add_argument("--force", action="store_true", help="Allow overwriting a channel that also lists non-Strata models")
    args = ap.parse_args()
    if args.status:
        show_channels(DB)
    elif args.to_35b:
        switch_channel("35b", explicit_id=args.channel_id, restart_service=not args.no_restart, force=args.force)
    elif args.to_qfn:
        switch_channel("qfn", explicit_id=args.channel_id, restart_service=not args.no_restart, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
