"""Stage 5.2 FX1: the D9 fix round's loop items that need the real wiring (the D5 fixture loop, fake jobs, no model).

- S-L2 / E-L2: the A/B, promotion and card prepare caps check and insert under one hold, so concurrent prepares never
  push the waiting count past the cap (the race AS review #7 fixed in hello_gate.prepare).
- D9 chaos J: a wipe's history is never sent again at a start (a loop run's resent run.ended respects the wipe, as the
  launcher's records do).
"""
from __future__ import annotations

import threading
import time

import pytest

from core.agents import launcher
from core.agents import loop_wiring as W
from loop_wiring_harness import LH

pytestmark = pytest.mark.timeout(900)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


def _one_version(tmp_path):
    from test_loop_d5_wiring import one_version
    return one_version(tmp_path)


def _slow_issue(h, monkeypatch, delay=0.05):
    """The nonce takes a moment (as a Hello verifier can): without one hold, every thread passes the cap check first."""
    real = h.presence.issue

    def slow(purpose, bind):
        time.sleep(delay)
        return real(purpose, bind)
    monkeypatch.setattr(h.presence, "issue", slow)


def _race(n, fn) -> tuple[int, int]:
    """`n` threads call `fn` at once: (answers, "too many pending" refusals). Anything else fails the test."""
    gate, ok, refused, other = threading.Barrier(n), [], [], []

    def one():
        gate.wait()
        try:
            fn()
            ok.append(1)
        except launcher.LaunchError as exc:
            (refused if exc.error == "too many pending" else other).append(exc.error)
    threads = [threading.Thread(target=one) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not other, other
    return len(ok), len(refused)


def test_concurrent_ab_prepares_never_pass_the_waiting_cap(tmp_path, monkeypatch):
    h, _run, v1, v2 = _one_version(tmp_path)
    _slow_issue(h, monkeypatch)
    body = {"repo": h.repo_id, "a": v1, "b": v2, "split": "dev", "privacy": "semi"}
    ok, refused = _race(16, lambda: h.wiring.ab_prepare(dict(body)))
    assert ok == launcher.MAX_PENDING and refused == 16 - launcher.MAX_PENDING
    assert len(h.wiring._ab_pending) == launcher.MAX_PENDING


def test_concurrent_promotion_prepares_never_pass_the_waiting_cap(tmp_path, monkeypatch):
    h, _run, _v1, v2 = _one_version(tmp_path)
    _slow_issue(h, monkeypatch)
    ok, refused = _race(16, lambda: h.prepare_promotion("go_live", v2))
    assert ok == launcher.MAX_PENDING and refused == 16 - launcher.MAX_PENDING
    assert len(h.wiring._promotions) == launcher.MAX_PENDING


def test_concurrent_launch_prepares_never_pass_the_waiting_cap(tmp_path, monkeypatch):
    h, _run, _v1, _v2 = _one_version(tmp_path)
    _slow_issue(h, monkeypatch)
    ok, refused = _race(12, lambda: h.wiring.prepare(h.body(iterations=1)))
    assert ok == launcher.MAX_PENDING and refused == 12 - launcher.MAX_PENDING
    assert len(h.wiring._pending) == launcher.MAX_PENDING


def test_a_card_retry_race_keeps_one_slot_per_card(tmp_path, monkeypatch):
    """The card prepare replaces its own card's slot; racing retries of one card leave exactly one waiting entry."""
    from d5_fixture import d5_harness
    h = d5_harness(tmp_path)
    run = h.start_loop(iterations=1)
    h.drive(run)
    card = h.wiring.detail({"run_id": run})["card"]
    assert card is not None
    _slow_issue(h, monkeypatch)
    ok, refused = _race(8, lambda: h.wiring.card_prepare({"run_id": run, "card_id": card["id"],
                                                          "decision": "approve"}))
    assert ok == 8 and refused == 0
    assert len([p for p in h.wiring._cards.values() if p.card_id == card["id"]]) == 1


def test_a_stopped_run_whose_end_is_not_handled_is_never_pruned(tmp_path, monkeypatch):
    """FX1 fix round (S3): a stopped run's unseen looks join the repo's count only at its end; pruning it before then
    would drop them from the pin's count. Control: once its end is handled, it may go."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    h.drive(run_id)
    if not run.stopped():
        h.wiring.stop({"run_id": run_id})
    h.drive(run_id, until=lambda: run.stopped() and not run.busy())
    monkeypatch.setattr(W, "MAX_RUNS_KEPT", 0)
    with run.lock:
        card = run.runner.pending_card()
        if card is not None:  # (a waiting card holds a run anyway: marked stale, it holds nothing)
            run.meta["stale_cards"] = [card["id"]]
        run.meta["run_ended"] = False  # (stopped; its end not handled yet)
    with h.launcher._lock:
        h.wiring.dump()
    assert run_id in h.wiring.runs
    with run.lock:
        run.meta["run_ended"] = True
    with h.launcher._lock:
        h.wiring.dump()
    assert run_id not in h.wiring.runs


def test_after_a_wipe_a_finished_loop_runs_events_are_never_sent_again(tmp_path):
    """Chaos J's resend must respect a wipe: the store was emptied on purpose, so the loop runs known then are marked and
    a later start sends nothing of theirs (as the launcher's _wiped records). Control: without the wipe, it is resent."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    h.drive(run_id)
    if not run.stopped():
        h.wiring.stop({"run_id": run_id})
    h.drive(run_id, until=lambda: run.stopped() and not run.busy())
    h.wiring.tick()
    assert run.meta.get("run_ended") is True
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert [e["type"] for e in h2.events if e["run_id"] == run_id] == ["run.started", "run.ended"]  # the control
    assert h2.wiring.counts["ends_resent"] == 1
    h2.launcher.forget_history()  # the user's wipe
    assert h2.run(run_id).meta["history_wiped"] is True
    h2.launcher.close()
    h3 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert not [e for e in h3.events if e["run_id"] == run_id] and h3.wiring.counts["ends_resent"] == 0
    assert W.META_KEYS >= {"history_wiped"}
