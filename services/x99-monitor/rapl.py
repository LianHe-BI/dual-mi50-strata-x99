#!/usr/bin/env python3
"""Publish sampled CPU package and DRAM watts without exposing raw RAPL counters."""

import json
from pathlib import Path
import time

POWER_CAP = Path("/sys/class/powercap")
SAMPLE = Path("/run/x99-monitor-power/rapl.json")
INTERVAL_S = 2.5


def read_counters():
    counters = {"cpu_w": {}, "dram_w": {}}
    for domain in POWER_CAP.glob("intel-rapl:*"):
        try:
            name = (domain / "name").read_text().strip()
        except OSError:
            continue
        if name.startswith("package-"):
            component = "cpu_w"
        elif name == "dram":
            component = "dram_w"
        else:
            continue
        try:
            energy = int((domain / "energy_uj").read_text())
            limit = int((domain / "max_energy_range_uj").read_text())
        except (OSError, ValueError):
            counters[component][domain] = None
        else:
            counters[component][domain] = (energy, limit)
    return counters


def watts(previous, current, elapsed):
    if not current or previous.keys() != current.keys() or not 0 < elapsed <= 10:
        return None
    delta_uj = 0
    for domain, reading in current.items():
        prior = previous[domain]
        if reading is None or prior is None or reading[1] != prior[1] or reading[1] <= 0:
            return None
        energy, limit = reading
        delta_uj += (energy - prior[0]) % limit
    return round(delta_uj / (elapsed * 1_000_000), 2)


def main():
    previous = read_counters()
    previous_time = time.monotonic()
    temp = SAMPLE.with_suffix(".tmp")
    while True:
        time.sleep(INTERVAL_S)
        current = read_counters()
        now = time.monotonic()
        sample = {key: watts(previous[key], data, now - previous_time) for key, data in current.items()}
        sample["t_mono"] = now
        temp.write_text(json.dumps(sample))
        temp.replace(SAMPLE)
        previous, previous_time = current, now


if __name__ == "__main__":
    main()
