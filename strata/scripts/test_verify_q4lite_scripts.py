#!/usr/bin/env python3
"""Unit tests for verify_q4lite_v2_prod.py and verify_q4lite_spill.py."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import verify_q4lite_spill as vspill
import verify_q4lite_v2_prod as vprod


class TestVerifyQ4LiteProd(unittest.TestCase):
    REAL_HISTORICAL_OVERFLOW_LINE = (
        "strata serve: KV streaming: 90.93% of 121203880 block reads hit VRAM, "
        "44299.4 MiB read from RAM - OVERFLOW (too few resident cells)"
    )

    def test_count_kv_overflow_real_historical_format(self):
        self.assertEqual(vprod.count_kv_overflow(self.REAL_HISTORICAL_OVERFLOW_LINE), 1)

    def test_count_kv_overflow_legacy_format(self):
        self.assertEqual(vprod.count_kv_overflow("strata: KV OVERFLOW on layer 12"), 1)

    def test_count_kv_overflow_clean_log(self):
        clean_log = "\n".join([
            "strata serve: KV streaming: 100.00% of 2457600 block reads hit VRAM, 0.0 MiB read from RAM",
            "strata generate: every expert is in the GPU caches (10240 of 10240)",
            "strata serve:   CUDA0 keeps its own prompt buffers (2.19 GiB of 2.66 GiB free): no loan",
        ])
        self.assertEqual(vprod.count_kv_overflow(clean_log), 0)

    def test_count_kv_overflow_mixed_lines(self):
        mixed = "\n".join([
            "normal line",
            self.REAL_HISTORICAL_OVERFLOW_LINE,
            "strata serve: KV streaming: 99.10% of 1000000 block reads hit VRAM, 12.0 MiB read from RAM",
            "warning: KV OVERFLOW detected",
            self.REAL_HISTORICAL_OVERFLOW_LINE,
        ])
        self.assertEqual(vprod.count_kv_overflow(mixed), 3)

    def test_slice_latest_boot_log_non_mtp_after_mtp(self):
        # Earlier MTP boot had an overflow, followed >16 KiB later by a clean non-MTP boot
        earlier_mtp = (
            "strata mtp: skipped unused dense.bin tensors\n"
            + self.REAL_HISTORICAL_OVERFLOW_LINE
            + "\n"
            + ("filler log line\n" * 1200)
        )
        later_non_mtp = (
            "strata generate: R4 hit path ON - resident experts are computed on the GPU\n"
            "strata generate: every expert is in the GPU caches (10240 of 10240)\n"
            "strata serve:   CUDA0 keeps its own prompt buffers: no loan\n"
        )
        sliced = vprod.slice_latest_boot_log(earlier_mtp + later_non_mtp)
        self.assertTrue(sliced.startswith("strata generate: R4 hit path ON"))
        self.assertEqual(vprod.count_kv_overflow(sliced), 0)

    def test_check_qfn_rollback_entry_label(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            self.assertEqual(vprod.check_qfn_rollback(data, "", data / "tuning/tbl.txt"), "N/A (35B-only host)")

            rel = data / "releases/x99-p18-v1.0"
            (rel / "bin").mkdir(parents=True)
            (rel / "profiles").mkdir(parents=True)
            (data / "tuning").mkdir(parents=True)

            qfn_bin = rel / "bin/strata-x99-p12-full"
            qfn_bin.write_text("#!/bin/sh\nexit 0\n")
            qfn_bin.chmod(qfn_bin.stat().st_mode | stat.S_IXUSR)
            (rel / "profiles/tier-d-par2.env").write_text("PROFILE_NAME=tier-d-par2\n")
            (data / "current-profile").write_text("tier-d-par2\n")
            tbl = data / "tuning/gfx906-rocblas-5.5.0.cd957402309.txt"
            tbl.write_text("# tuning table\n")
            (data / "current").symlink_to(rel)

            res = vprod.check_qfn_rollback(data, "x99-p18-v1.0", tbl)
            self.assertEqual(res, "PRESENT (x99-p18-v1.0)")
            self.assertNotIn("INTACT", res)


class TestVerifyQ4LiteSpill(unittest.TestCase):
    def test_dynamic_wait_deadline_paced_150_mbs(self):
        # 350K tokens ~ 4,630.5 MiB -> ~30.9s raw write at 150 MiB/s -> 2.5x safety = ~77.2s
        t_150 = vspill.compute_spill_wait_timeout_s(350000, 150)
        self.assertGreater(t_150, 31.0)
        self.assertGreaterEqual(t_150, 70.0)
        self.assertLessEqual(t_150, 180.0)

    def test_dynamic_wait_deadline_uncapped_and_caps(self):
        self.assertGreaterEqual(vspill.compute_spill_wait_timeout_s(350000, 0), 45.0)
        self.assertEqual(vspill.compute_spill_wait_timeout_s(350000, 10), 180.0)
        self.assertEqual(vspill.compute_spill_wait_timeout_s(350000, 1000), 45.0)

    def test_resolve_spill_write_mbs_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "q4lite-par4-512k.env"
            prof.write_text("SPILL_WRITE_MBS=120\n")
            # CLI wins over env and profile
            self.assertEqual(vspill.resolve_spill_write_mbs(80, {"STRATA_SPILL_WRITE_MBS": "200"}, prof), 80)
            self.assertEqual(vspill.resolve_spill_write_mbs(0, {"STRATA_SPILL_WRITE_MBS": "200"}, prof), 0)
            # Env wins over profile
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {"STRATA_SPILL_WRITE_MBS": "200"}, prof), 200)
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {"STRATA_SPILL_WRITE_MBS": "0"}, prof), 0)
            # Profile wins over default
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {}, prof), 120)
            # Default fallback when profile missing
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {}, Path(td) / "missing.env"), 150)

    def test_resolve_spill_write_mbs_shell_default_syntax(self):
        with tempfile.TemporaryDirectory() as td:
            prof_default = Path(td) / "shell_default.env"
            prof_default.write_text('SPILL_WRITE_MBS="${SPILL_WRITE_MBS:-180}"\n')
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {}, prof_default), 180)
            prof_zero = Path(td) / "shell_zero.env"
            prof_zero.write_text('SPILL_WRITE_MBS="${SPILL_WRITE_MBS:-0}"\n')
            self.assertEqual(vspill.resolve_spill_write_mbs(None, {}, prof_zero), 0)

    def test_detect_spill_started_real_log_lines(self):
        no_evict = (
            "strata serve: conversation cache: parked 215067 tokens in 1680.3 ms; "
            "parked=4 bytes=14195100880 evictions=0 snapshot_bytes=3112483256 "
            "reused_kv_bytes=0 expired=0 short_dropped=0 long_spilled=0\n"
        )
        self.assertFalse(vspill.detect_spill_started(no_evict, target_tokens=350062, base_long_spilled=0))

        evict_line = (
            "strata serve: conversation cache: parked 215067 tokens in 1689.3 ms; "
            "parked=4 bytes=12449933024 evictions=1 snapshot_bytes=3112483256 "
            "reused_kv_bytes=0 expired=0 short_dropped=0 long_spilled=1\n"
        )
        self.assertTrue(vspill.detect_spill_started(evict_line, target_tokens=350062, base_long_spilled=0))
        # If base_long_spilled was already 1, same cumulative counter does not falsely trigger
        self.assertFalse(vspill.detect_spill_started(evict_line, target_tokens=350062, base_long_spilled=1))

        tiered_cleanup = (
            "strata serve: conversation cache: tiered cleanup during park: "
            "+expired=0 +short_dropped=0 +long_spilled=1 (totals: expired=0 short_dropped=0 long_spilled=1, ram short=0 long=3)\n"
        )
        self.assertTrue(vspill.detect_spill_started(tiered_cleanup, target_tokens=350062, base_long_spilled=0))

        direct_async = (
            "strata serve: conversation cache: direct-spilled 350063 tokens "
            "(oversize RAM budget; snapshot 4632 MiB, held 0 MiB, budget 14336 MiB, async) in 1800.0 ms\n"
        )
        self.assertTrue(vspill.detect_spill_started(direct_async, target_tokens=350062, base_long_spilled=0))

        ram_floor_evict = (
            "strata serve: conversation cache: evicted 1 parked conversation to admit this snapshot "
            "(3112 MiB plus 2048 MiB floor)\n"
        )
        self.assertTrue(vspill.detect_spill_started(ram_floor_evict, target_tokens=350062, base_long_spilled=0))

    def test_wait_for_spill_completion_waits_past_25s_for_paced_write(self):
        # Simulate a 350K spill evicted at t=0 and finishing at t=33s (paced 150 MiB/s)
        clock = {"t": 0.0}

        def fake_monotonic():
            return clock["t"]

        def fake_sleep(dt):
            clock["t"] += dt

        def fake_log():
            base = (
                "strata serve: conversation cache: parked 215067 tokens in 1689.3 ms; "
                "parked=4 bytes=12449933024 evictions=1 snapshot_bytes=3112483256 "
                "reused_kv_bytes=0 expired=0 short_dropped=0 long_spilled=1\n"
            )
            if clock["t"] >= 33.0:
                base += (
                    "strata serve: conversation cache: spilled 350063 tokens (2 stages) to the SSD tier "
                    "(evicted from RAM, written in the background) in 31200.0 ms; on SSD 1, 4632 MiB\n"
                )
            return base

        deadline = vspill.compute_spill_wait_timeout_s(350062, 150)
        written, started = vspill.wait_for_spill_completion(
            fake_log,
            target_tokens=350062,
            deadline_s=deadline,
            base_long_spilled=0,
            settle_s=0.0,
            poll_interval_s=1.0,
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
        )
        self.assertTrue(started)
        self.assertEqual(written, 350063)
        self.assertEqual(clock["t"], 33.0)


if __name__ == "__main__":
    unittest.main()
