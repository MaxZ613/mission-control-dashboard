"""core/system.py: the SystemSampler with a fake psutil and a fake clock (the real psutil is only in the live test)."""

import json
import logging
import math
import os
import sys
import threading
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import wait_until
from hypothesis import find, given, settings
from hypothesis import strategies as st

from core import system
from core.errors import SourceUnavailable
from core.system import SystemSampler, SystemUnavailable


CpuTimes = namedtuple("CpuTimes", "user system idle")


class FakePsutil:
    """Just the five psutil calls the sampler makes. Set an attribute to an exception to make that call raise.
    `cpu` is the busy percent of the next interval: each cpu_times() call adds `cpu` busy and 100 - `cpu` idle
    seconds, so the sampler's delta between two calls is exactly `cpu`. A value that is not a finite number is
    returned raw in `user` (so the sampler sees it) and does not move the counters."""

    def __init__(self, cpu=10.0, ram=20.0, disk=30.0, net=(0, 0), dio=(0, 0)):
        self.cpu, self.ram, self.disk, self.net, self.dio = cpu, ram, disk, net, dio
        self.cpu_calls = 0
        self._busy, self._idle = 1000.0, 5000.0  # CPU seconds since "boot"
        self.disk_paths = []
        self.net_hook = None  # called inside net_io_counters (a test can block a sample there)

    @staticmethod
    def _get(value):
        if isinstance(value, BaseException):
            raise value
        return value

    def cpu_times(self):
        self.cpu_calls += 1
        value = self._get(self.cpu)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return CpuTimes(user=value, system=0.0, idle=self._idle)
        self._busy += value
        self._idle += 100 - value
        return CpuTimes(user=self._busy, system=0.0, idle=self._idle)

    def virtual_memory(self):
        self._get(self.ram)
        return SimpleNamespace(percent=self.ram)

    def disk_usage(self, path):
        self.disk_paths.append(path)
        self._get(self.disk)
        return SimpleNamespace(percent=self.disk)

    def net_io_counters(self):
        if self.net_hook:
            self.net_hook()
        net = self._get(self.net)
        return None if net is None else SimpleNamespace(bytes_recv=net[0], bytes_sent=net[1])

    def disk_io_counters(self):
        dio = self._get(self.dio)
        return None if dio is None else SimpleNamespace(read_bytes=dio[0], write_bytes=dio[1])


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def make(**kwargs):
    ps, clock = FakePsutil(**kwargs), Clock()
    return SystemSampler(ps, clock, path="C:\\"), ps, clock


# --- rates -----------------------------------------------------------------------------------------------------------

def test_the_constructor_primes_so_the_first_sample_already_has_real_rates():
    sampler, ps, clock = make(net=(1000, 500), dio=(0, 0))
    assert ps.cpu_calls == 1  # primed like V1: the first sample's CPU figure covers the time since construction
    ps.net, ps.dio, clock.now = (3000, 1500), (1000, 2000), 102.0  # 2 s since the sampler was created
    first = sampler.sample()
    assert first == {"cpu_pct": 10.0, "ram_pct": 20.0, "disk_pct": 30.0, "disk_path": "C:\\",
                     "net": {"recv_bps": 1000.0, "sent_bps": 500.0}, "disk_io": {"read_bps": 500.0, "write_bps": 1000.0}}
    ps.net, ps.dio, clock.now = (3000 + 4000, 1500), (1000, 2000 + 1000), 106.0  # later samples use their own elapsed time
    second = sampler.sample()
    assert second["net"] == {"recv_bps": 1000.0, "sent_bps": 0.0} and second["disk_io"] == {"read_bps": 0.0, "write_bps": 250.0}


def test_the_elapsed_time_has_a_floor_of_a_tenth_of_a_second():
    sampler, ps, clock = make(net=(0, 0))
    ps.net = (50, 25)  # same clock reading: 50 bytes over max(0.1, 0) s
    assert sampler.sample()["net"] == {"recv_bps": 500.0, "sent_bps": 250.0}
    ps.net, clock.now = (60, 25), 100.05  # 0.05 s later: still 0.1
    assert sampler.sample()["net"]["recv_bps"] == 100.0
    ps.net, clock.now = (160, 25), 100.35  # 100 bytes in 0.3 s: rounded to one decimal
    assert sampler.sample()["net"]["recv_bps"] == 333.3


@pytest.mark.parametrize("counter", ["recv", "sent", "read", "write"])
def test_a_counter_that_went_down_gives_zero_not_a_negative_rate(counter):
    sampler, ps, clock = make(net=(1000, 1000), dio=(1000, 1000))
    ps.net = (500 if counter == "recv" else 2000, 500 if counter == "sent" else 2000)
    ps.dio = (500 if counter == "read" else 2000, 500 if counter == "write" else 2000)
    clock.now = 101.0
    sample = sampler.sample()
    rates = {"recv": sample["net"]["recv_bps"], "sent": sample["net"]["sent_bps"],
             "read": sample["disk_io"]["read_bps"], "write": sample["disk_io"]["write_bps"]}
    assert rates[counter] == 0.0 and all(value == 1000.0 for key, value in rates.items() if key != counter)


def test_missing_disk_counters_give_zero_disk_rates_and_missing_network_counters_keep_the_previous_reading():
    sampler, ps, clock = make(net=(1000, 1000), dio=(1000, 1000))
    ps.dio, ps.net, clock.now = None, None, 101.0
    sample = sampler.sample()
    assert sample["disk_io"] == {"read_bps": 0.0, "write_bps": 0.0} and sample["net"] == {"recv_bps": 0.0, "sent_bps": 0.0}
    ps.net, ps.dio, clock.now = (5000, 1000), (6000, 1000), 105.0  # the adapter and the disk counters are back
    sample = sampler.sample()
    # the readings from t=100 were kept, so the rates cover the whole 5 s gap: 4000 / 5 = 800 (not 4000 / 4)
    assert sample["net"]["recv_bps"] == 800.0 and sample["disk_io"] == {"read_bps": 1000.0, "write_bps": 0.0}


# --- percentages ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["cpu", "ram", "disk"])
@pytest.mark.parametrize(
    "raw, expected",
    [(100.4, 100.0), (250, 100.0), (-1, 0.0), (-0.01, 0.0), (0, 0.0), (12.34, 12.3), (12.36, 12.4), (47, 47.0)],
)
def test_percentages_are_clamped_to_0_100_and_rounded_to_one_decimal(field, raw, expected):
    sampler, ps, _ = make()
    setattr(ps, field, raw)
    assert sampler.sample()[{"cpu": "cpu_pct", "ram": "ram_pct", "disk": "disk_pct"}[field]] == expected


@pytest.mark.parametrize("field", ["cpu", "ram", "disk"])
@pytest.mark.parametrize("raw", [float("nan"), float("inf"), -float("inf"), None, "50", True, [1]], ids=repr)
def test_a_percentage_that_is_not_a_finite_number_is_a_failure(field, raw):
    sampler, ps, _ = make()
    setattr(ps, field, raw)
    with pytest.raises(SystemUnavailable) as caught:
        sampler.sample()
    assert isinstance(caught.value, SourceUnavailable)


# --- CPU from the sampler's own readings ----------------------------------------------------------------------------------

def test_cpu_comes_from_the_samplers_own_readings_whatever_thread_samples():
    # Regression (2026-11-14): psutil 7's cpu_percent(interval=None) keeps its previous reading per thread, and the
    # refresher samples on a new thread each time, so the dashboard showed 0% or 100%. The sampler must not depend on
    # which thread calls it.
    sampler, ps, clock = make(cpu=37.0)
    results = []
    for percent in (37.0, 5.0, 91.5):
        ps.cpu = percent
        clock.now += 1.0
        worker = threading.Thread(target=lambda: results.append(sampler.sample()["cpu_pct"]))
        worker.start()
        worker.join()
    assert results == [37.0, 5.0, 91.5]
    assert not hasattr(ps, "cpu_percent")  # the fake has no cpu_percent: calling it would fail the test


def test_cpu_with_no_time_passed_or_a_counter_going_backwards_is_zero_not_an_error():
    sampler, ps, clock = make()
    ps.cpu_times = lambda: CpuTimes(user=1000.0, system=0.0, idle=5000.0)
    sampler.sample()  # whatever this interval gives, the next reading is identical
    clock.now += 1.0
    assert sampler.sample()["cpu_pct"] == 0.0  # no CPU time passed
    ps.cpu_times = lambda: CpuTimes(user=10.0, system=0.0, idle=10.0)  # counters reset (lower than before)
    clock.now += 1.0
    assert sampler.sample()["cpu_pct"] == 0.0


def test_iowait_counts_as_idle_and_guest_time_is_not_counted_twice():
    Linux = namedtuple("Linux", "user nice system idle iowait irq softirq steal guest guest_nice")
    readings = iter([Linux(100, 0, 0, 100, 0, 0, 0, 0, 50, 0), Linux(130, 0, 0, 140, 30, 0, 0, 0, 80, 0)])
    ps = FakePsutil()
    ps.cpu_times = lambda: next(readings)
    sampler = SystemSampler(ps, Clock(), path="C:\\")
    # deltas: user 30 (guest 30 is inside it, not added), idle 40 + iowait 30 -> total 100, busy 30
    assert sampler.sample()["cpu_pct"] == 30.0


def test_a_superseded_sample_does_not_move_the_cpu_reading():
    sampler, ps, clock = make(cpu=50.0)
    clock.now = 99.0  # older than the sampler's last reading: refused
    with pytest.raises(SystemUnavailable):
        sampler.sample()
    ps.cpu, clock.now = 10.0, 101.0
    # the refused sample's 50% interval is still in the window: (50 + 10) / 2
    assert sampler.sample()["cpu_pct"] == 30.0


# --- failures keep the state -----------------------------------------------------------------------------------------------

CALLS = {"cpu": "cpu_times", "ram": "virtual_memory", "disk": "disk_usage", "net": "net_io_counters", "dio": "disk_io_counters"}


@pytest.mark.parametrize("attr", list(CALLS))
def test_a_failing_psutil_call_is_system_unavailable_and_the_next_rates_cover_the_whole_gap(attr):
    sampler, ps, clock = make(net=(0, 0), dio=(0, 0))
    good = {"cpu": 10.0, "ram": 20.0, "disk": 30.0, "net": (0, 0), "dio": (0, 0)}
    setattr(ps, attr, PermissionError("denied: C:\\Users\\someone\\secret\\file.txt"))
    clock.now = 101.0
    with pytest.raises(SystemUnavailable) as caught:
        sampler.sample()
    assert str(caught.value) == f"{CALLS[attr]}: PermissionError"  # the type only: the message can hold a path
    assert "secret" not in str(caught.value)
    setattr(ps, attr, good[attr])
    ps.net, ps.dio, clock.now = (10_000, 0), (0, 5_000), 105.0
    sample = sampler.sample()  # the failed sample moved no counters: 5 s of change, not 4
    assert sample["net"]["recv_bps"] == 2000.0 and sample["disk_io"]["write_bps"] == 1000.0


def test_one_warning_per_change_of_reason_not_one_per_failing_sample(caplog):
    sampler, ps, clock = make()
    with caplog.at_level(logging.INFO, logger="core.system"):
        ps.cpu = OSError("x")
        for _ in range(4):
            with pytest.raises(SystemUnavailable):
                sampler.sample()
        ps.cpu = 10.0
        sampler.sample()  # a success logs nothing
        ps.cpu = OSError("x")
        with pytest.raises(SystemUnavailable):
            sampler.sample()  # failing again after a success is a new episode
        ps.ram = OSError("y")
        ps.cpu = 10.0
        with pytest.raises(SystemUnavailable):
            sampler.sample()  # a different reason
    levels = [r.levelno for r in caplog.records if r.name == "core.system"]
    assert levels == [logging.WARNING] * 3


# --- threads ---------------------------------------------------------------------------------------------------------------

def test_a_late_sample_that_finishes_after_a_newer_one_cannot_move_the_counters_back():
    sampler, ps, clock = make(net=(0, 0))
    gate, inside = threading.Event(), threading.Event()
    blocked = []

    def hook():
        if not blocked:  # only the first (late) sample blocks inside its net call
            blocked.append(1)
            inside.set()
            gate.wait(10)

    ps.net_hook = hook
    ps.net, clock.now = (1000, 0), 101.0
    outcome = []

    def late():
        try:
            outcome.append(sampler.sample())
        except SystemUnavailable as exc:
            outcome.append(exc)

    worker = threading.Thread(target=late, daemon=True)
    worker.start()
    try:
        assert inside.wait(5)
        ps.net, clock.now = (9000, 0), 109.0
        newer = sampler.sample()  # a newer sample completes while the first is stuck
        assert newer["net"]["recv_bps"] == 1000.0  # (9000 - 0) / 9 s
    finally:
        gate.set()
    worker.join(5)
    assert wait_until(lambda: bool(outcome)) and isinstance(outcome[0], SystemUnavailable)  # refused, not committed
    ps.net, clock.now = (9500, 0), 110.0
    assert sampler.sample()["net"]["recv_bps"] == 500.0  # measured from the newer reading (9000 at t=109)


def test_concurrent_samples_never_leave_the_state_older_than_the_newest_sample():
    sampler, ps, clock = make(net=(0, 0))
    errors, stop = [], threading.Event()
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # force thread switches inside the critical section
    try:
        def run(_):
            for _step in range(300):
                try:
                    sampler.sample()
                except SystemUnavailable:
                    pass
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

        # Each call reads the shared fake clock; threads advance it, so readings arrive out of order.
        def advance():
            for step in range(1, 600):
                clock.now = 100.0 + step
                ps.net = (step * 10, 0)

        threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(4)] + [threading.Thread(target=advance, daemon=True)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    finally:
        sys.setswitchinterval(old)
    assert not errors
    clock.now, ps.net = 10_000.0, (10**9, 0)
    final = sampler.sample()  # the stored reading must be a sane one: no negative or absurd rate
    assert 0.0 <= final["net"]["recv_bps"] < 10**9


# --- the disk path ---------------------------------------------------------------------------------------------------------

def test_the_disk_path_is_a_parameter_and_defaults_to_the_drive_root_of_the_project_not_the_current_directory(monkeypatch, tmp_path):
    ps = FakePsutil()
    assert SystemSampler(ps, Clock(), path="D:\\data").sample()["disk_path"] == "D:\\data" and ps.disk_paths == ["D:\\data"]
    monkeypatch.setattr(system, "ROOT", Path("Z:/projects/dashboard"))
    monkeypatch.chdir(tmp_path)  # the current directory must not matter
    default = SystemSampler(ps, Clock()).sample()["disk_path"]
    assert default == os.path.splitdrive("Z:/projects/dashboard")[0] + os.sep
    assert system.default_disk_path() == default


# --- property: arbitrary readings never break the contract -------------------------------------------------------------------

DANGEROUS_COUNTERS = [0, 1, 1000, 2**31, 2**63, 2**64, 10**30, 1e308, -1, -5000]
COUNTER = st.one_of(st.sampled_from(DANGEROUS_COUNTERS), st.integers(0, 10**12), st.floats(allow_nan=True, allow_infinity=True),
                    st.none(), st.just(True), st.just("7"))
DT = st.sampled_from([0.0, 0.0, 0.05, 1.0, 1e6, -1.0])  # equal readings, tiny, normal, huge, and a clock that went back
PERCENT = st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.integers(-500, 500), st.none(), st.text(max_size=3))
STEP = st.tuples(DT, st.one_of(st.none(), st.tuples(COUNTER, COUNTER)), st.one_of(st.none(), st.tuples(COUNTER, COUNTER)), PERCENT)
STEPS = st.lists(STEP, min_size=1, max_size=12)


@settings(max_examples=200, deadline=None)
@given(initial=st.tuples(COUNTER, COUNTER), steps=STEPS)
def test_arbitrary_readings_never_give_a_bad_rate_or_any_error_but_system_unavailable(initial, steps):
    ps, clock = FakePsutil(net=initial, dio=initial), Clock(1000.0)
    sampler = SystemSampler(ps, clock, path="C:\\")
    for dt, net, dio, percent in steps:
        clock.now += dt
        ps.net, ps.dio, ps.cpu = net, dio, percent
        try:
            sample = sampler.sample()
        except SystemUnavailable:
            continue
        rates = [*sample["net"].values(), *sample["disk_io"].values()]
        assert all(isinstance(r, float) and math.isfinite(r) and r >= 0.0 for r in rates)
        assert 0.0 <= sample["cpu_pct"] <= 100.0
        json.dumps(sample, allow_nan=False)


def test_the_generator_really_produces_decreasing_counters_huge_values_and_equal_timestamps():
    # The step 4 lesson: a property test is only as good as its generator. Each find() fails the test if the
    # strategy cannot produce that dangerous shape.
    def has(predicate):
        find(STEPS, predicate, settings=settings(max_examples=2000, database=None))

    has(lambda steps: any(dt == 0.0 for dt, *_ in steps))
    has(lambda steps: any(net and 2**63 in net for _, net, _, _ in steps))
    has(lambda steps: any(dio and -1 in dio for _, _, dio, _ in steps))
    has(lambda steps: any(isinstance(p, float) and math.isnan(p) for *_, p in steps))
    has(lambda steps: any(dt < 0 for dt, *_ in steps))


def test_the_sampler_takes_its_lock_around_the_compare_and_commit_of_every_completed_sample(monkeypatch):
    # The race itself (a late sample slipping between another's check and commit) cannot be forced from outside
    # without a hook inside a ten-instruction critical section, so this pins the mechanism: the lock is used.
    acquired, real_lock = [], threading.Lock

    class CountingLock:
        def __init__(self):
            self._lock = real_lock()

        def __enter__(self):
            acquired.append(1)
            return self._lock.__enter__()

        def __exit__(self, *exc):
            return self._lock.__exit__(*exc)

    monkeypatch.setattr(system.threading, "Lock", CountingLock)
    sampler, ps, clock = make(net=(0, 0))
    for step in range(1, 4):
        clock.now = 100.0 + step
        sampler.sample()
    assert len(acquired) == 3
