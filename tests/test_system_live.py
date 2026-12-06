"""Opt-in live check of the real psutil on this machine: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import json
import os
import time

import pytest

from core.system import SystemSampler

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_sampler_shape_and_ranges():
    sampler = SystemSampler()
    time.sleep(0.5)
    for _ in range(2):
        sample = sampler.sample()
        assert set(sample) == {"cpu_pct", "ram_pct", "disk_pct", "disk_path", "net", "disk_io"}
        assert all(0.0 <= sample[key] <= 100.0 for key in ("cpu_pct", "ram_pct", "disk_pct"))
        assert sample["ram_pct"] > 0 and sample["disk_pct"] > 0
        assert os.path.exists(sample["disk_path"])
        assert all(value >= 0.0 for group in ("net", "disk_io") for value in sample[group].values())
        json.dumps(sample, allow_nan=False)
        time.sleep(0.3)


def test_live_cpu_is_real_when_each_sample_runs_on_a_new_thread():
    # Regression (2026-11-14): the refresher samples on a new thread each time, and psutil 7's cpu_percent keeps its
    # previous reading per thread, so the old sampler gave 0.0 (or 100.0) almost every time.
    import threading

    stop = threading.Event()
    burner = threading.Thread(target=lambda: [None for _ in iter(stop.is_set, True)], daemon=True)  # keeps a core busy
    burner.start()
    try:
        sampler = SystemSampler()
        readings = []
        for _ in range(3):
            time.sleep(0.5)
            worker = threading.Thread(target=lambda: readings.append(sampler.sample()["cpu_pct"]))
            worker.start()
            worker.join()
    finally:
        stop.set()
    assert all(0.0 < value < 100.0 for value in readings), readings
