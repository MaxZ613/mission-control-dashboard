"""Stage 5.1 C5b fix round M-c: the loop routes end to end (server.py -> CollectorClient -> a real channel server with the
collector's own loop routes -> the launcher's loop wiring over temp repositories), and attention() over a store holding a
real loop's events plus loop-filed and plain sessions.

Nothing reaches a real claude (the harness plays the proposer; an eval runs the template's fake model)."""

from __future__ import annotations

import threading
import types
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from core.agents import api, channel, collector, launcher, schema
from core.agents.store import Store, to_ts
from loop_wiring_harness import LH, SALT_OF, idle_proposer
from test_agents_api import KEY, agents_app, signed
from tools import demo_agents as da

pytestmark = pytest.mark.timeout(240)


class LoopCollector:
    """The collector's own loop routes on a real channel server, over the harness's launcher."""

    def __init__(self, h: LH, key=KEY):
        self.launcher, self.stop = h.launcher, threading.Event()
        self.server = channel.ChannelServer(0, collector.loop_routes(self, channel.AppPrincipal(key)))
        self.port = self.server.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@pytest.fixture
def routed(tmp_path):
    h = LH(tmp_path / "h")
    store_path = tmp_path / "agents.sqlite3"
    Store(store_path, SALT_OF).close()
    fake = LoopCollector(h)
    try:
        with TestClient(agents_app(store_path, collector=api.CollectorClient(KEY, port=fake.port))) as client:
            yield h, client
    finally:
        fake.close()


def test_every_loop_route_refuses_an_unsigned_request(routed):
    _h, client = routed
    for method, path in (("GET", "/api/agents/loops"), ("GET", "/api/agents/loops/" + "1" * 8 + "-1111-4111-8111-" + "1" * 12),
                         *(("POST", f"/api/agents/loops/{p}") for p in ("options", "pin", "prepare", "commit",
                                                                         "card/prepare", "card/commit", "stop"))):
        response = client.request(method, path, json={} if method == "POST" else None)
        assert response.status_code == 401 and "X-MC-Auth-Response" not in response.headers, path


def test_the_list_and_detail_are_signed_verified_and_shaped(routed):
    h, client = routed
    empty = signed(client, "GET", "/api/agents/loops?privacy=off")
    assert empty.status_code == 200 and empty.verified and empty.json() == {"loops": [], "state_note": None}
    run_id = h.start_loop()
    listed = signed(client, "GET", "/api/agents/loops?privacy=semi")
    assert listed.status_code == 200 and listed.verified
    (row,) = listed.json()["loops"]
    assert set(row) == set(api.LOOP_ROW_KEYS) and row["run_id"] == run_id
    detail = signed(client, "GET", f"/api/agents/loops/{run_id}?privacy=full")
    assert detail.status_code == 200 and detail.verified and detail.json()["meta"]["repo"] is None
    unknown = signed(client, "GET", "/api/agents/loops/00000000-0000-4000-8000-000000000000")
    assert unknown.status_code == 404 and unknown.verified


@pytest.mark.parametrize("path, body", [
    ("options", {"privacy": "off", "extra": 1}), ("options", {"privacy": "loud"}), ("pin", {"commit": "a" * 40}),
    ("pin", {"repo": "h:0", "commit": "not a commit"}), ("prepare", {"repo": "h:0"}), ("commit", {"launch_id": 1}),
    ("card/prepare", {"run_id": "x", "card_id": "y", "decision": "approve"}), ("card/commit", {"prepare_id": "p"}),
    ("stop", {"run_id": "../../x"}), ("stop", []),
])
def test_a_badly_shaped_body_is_a_signed_400_before_the_collector(routed, path, body):
    h, client = routed
    seen = []
    h.wiring.stop = lambda b: seen.append(b)
    response = signed(client, "POST", f"/api/agents/loops/{path}", body)
    assert response.status_code == 400 and response.verified and response.json()["detail"] == {"message": "invalid request", "error": "invalid body"}
    assert seen == []


def test_options_and_stop_go_through_to_the_wiring(routed):
    h, client = routed
    options = signed(client, "POST", "/api/agents/loops/options", {"privacy": "off"})
    assert options.status_code == 200 and options.verified
    assert [r["id"] for r in options.json()["repos"]] == [h.repo_id]
    run_id = h.start_loop()
    stopped = signed(client, "POST", "/api/agents/loops/stop", {"run_id": run_id})
    assert stopped.status_code == 200 and stopped.verified and stopped.json() == {"ok": True, "run_id": run_id,
                                                                                  "status": "stopped"}
    assert h.run(run_id).stopped()
    again = signed(client, "POST", "/api/agents/loops/stop", {"run_id": run_id})
    assert again.status_code == 409 and again.verified and again.json()["detail"]["error"] == "not running"


def test_a_collector_answer_of_the_wrong_shape_is_refused_not_relayed(routed):
    h, client = routed
    h.wiring.list_rows = lambda privacy: {"ok": True, "loops": [{"run_id": "x", "secret": "planted"}]}
    bad = signed(client, "GET", "/api/agents/loops?privacy=off")
    assert bad.status_code == 502 and bad.verified and "planted" not in bad.text
    h.wiring.options = lambda body: {"ok": True, "repos": [{"name": "a\nb" * 400}]}
    worse = signed(client, "POST", "/api/agents/loops/options", {"privacy": "off"})
    assert worse.status_code == 502 and worse.verified
    h.wiring.prepare = lambda body: {"ok": True, "launch_id": "nope", "nonce": "0" * 32, "summary": "x"}
    body = {**h.body(), "privacy": "off"}
    assert signed(client, "POST", "/api/agents/loops/prepare", body).status_code == 502


def test_the_server_forwards_a_prepare_with_repeats_as_the_app_sends_it(routed):
    """C9 hand check: the app always sends `repeats` (RG); the server's shape filter refused it as an unknown key, so every
    new loop failed with 400 "invalid request" before the collector saw it. The wiring checks the value's bounds."""
    h, client = routed
    seen = []
    h.wiring.prepare = lambda body: seen.append(dict(body)) or {"ok": True, "launch_id": "nope", "nonce": "0" * 32,
                                                                 "summary": "x"}
    for repeats in (1, 3):
        signed(client, "POST", "/api/agents/loops/prepare", {**h.body(), "privacy": "off", "repeats": repeats})
    assert [b.get("repeats") for b in seen] == [1, 3]  # forwarded to the collector, not refused at the server
    seen.clear()
    without = {k: v for k, v in h.body().items() if k != "repeats"}  # (the harness's body names 1: DR)
    signed(client, "POST", "/api/agents/loops/prepare", {**without, "privacy": "off"})
    assert len(seen) == 1 and "repeats" not in seen[0]  # still optional
    seen.clear()
    bad = signed(client, "POST", "/api/agents/loops/prepare", {**h.body(), "privacy": "off", "planted": 1})
    assert bad.status_code == 400 and seen == []  # any other unknown key is still refused at the server


def test_a_card_prepare_summary_is_re_hashed_by_the_server(routed):
    h, client = routed
    run_id = h.start_loop()
    h.drive(run_id)
    card = h.wiring.detail({"run_id": run_id})["card"]
    prepared = signed(client, "POST", "/api/agents/loops/card/prepare",
                      {"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    assert prepared.status_code == 200 and prepared.verified
    p = prepared.json()
    import hashlib
    assert p["summary_sha256"] == hashlib.sha256(p["summary"].encode()).hexdigest()
    commit = h.run(run_id).runner._version(card["version"])["commit"]
    assert f"Commit: {commit}" in p["summary"].splitlines()  # fix round L-a
    done = signed(client, "POST", "/api/agents/loops/card/commit",
                  {"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                   "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})
    assert done.status_code == 200 and done.verified and done.json()["decision"] == "approve"
    assert done.json()["active_version"] == card["version"]


# --- attention() end to end over a real loop's events -------------------------------------------------------------------------
def _view(tmp_path, events, now):
    path = tmp_path / "att.sqlite3"
    with Store(path, SALT_OF) as store:
        store.append(events)
    view = api.AgentsView(path, clock=lambda: now)
    view.load_launch_settings = lambda: launcher.LaunchSettings()
    return view


def _sessions(loop_run, at):
    child = da.run_id("claude-code", 701)
    plain = da.run_id("claude-code", 702)
    ts = to_ts(at - timedelta(minutes=5))
    later = to_ts(at - timedelta(minutes=4))
    events = [da.started(child, ts, parent=loop_run, link="loop"), da.started(plain, ts),
              da.usage(child, later, 1, parent=loop_run), da.turn_ended(child, later), da.turn_ended(plain, later),
              da.status(child, later, "waiting_input", "input needed"), da.status(plain, later, "waiting_input", "input needed")]
    return child, plain, events


def test_attention_counts_a_waiting_card_and_leaves_the_loops_sessions_out_of_every_list(tmp_path):
    h = LH(tmp_path / "h")
    run_id = h.start_loop()
    h.drive(run_id)  # a card waits
    now = datetime.fromtimestamp(h.clock.wall(), tz=timezone.utc) + timedelta(minutes=10)
    child, plain, sessions = _sessions(run_id, now)
    view = _view(tmp_path, [*h.events, *sessions], now)
    answer = api.attention(view, "off", now=now)
    listed = {i["run_id"] for key in ("items", "your_turn", "stuck") for i in answer[key]}
    assert plain in listed and child not in listed and run_id not in listed
    assert not [a for a in answer["alerts"] if a.get("run_id") in (child, run_id)]
    assert answer["cards_waiting"] == 1
    assert answer["count"] == len(answer["items"]) + len(answer["stuck"]) + 1
    # the card decided: no longer waiting
    h.decide(run_id)
    view = _view(tmp_path / "2", [*h.events, *sessions], now)
    after = api.attention(view, "off", now=now)
    assert after["cards_waiting"] == 0 and after["count"] == len(after["items"]) + len(after["stuck"])


def test_a_marked_session_is_a_child_of_its_loop_with_its_usage_on_it(tmp_path):
    h = LH(tmp_path / "h")
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer, until=lambda: bool(h.run(run_id).children))
    now = datetime.fromtimestamp(h.clock.wall(), tz=timezone.utc) + timedelta(minutes=10)
    child, _plain, sessions = _sessions(run_id, now)
    view = _view(tmp_path, [*h.events, *sessions], now)
    detail = api.run_detail(view, run_id, "off", now=now)
    assert [c["run_id"] for c in detail["children"] if c["link"] == "loop"] == [child]
    mine = api.run_detail(view, child, "off", now=now)
    assert mine["run"]["parent_run_id"] == run_id and mine["run"]["link"] == "loop"
    assert mine["usage"]["total"] > 0  # the session's own usage, filed under the loop (the loop page's spend is the runner's)


def test_a_restart_is_refused_while_a_loop_eval_runs_and_a_loop_child_waits_while_a_restart_is_under_way(tmp_path):
    h = LH(tmp_path / "h")
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()
    assert any(c["role"] == "eval" and c["status"] == "running" for c in h.run(run_id).children.values())
    with h.launcher._lock:
        assert h.launcher._restart_blockers() >= 1
    h.launcher._restart_under_way = lambda: True
    run = h.run(run_id)
    spawned = len(h.jobs.spawned)
    from core.agents import loop_runner as lr
    out = h.wiring._start_child(run, lr.StartChild("w99.i1.c1.practice", "eval", 2, run.meta["pin"], "train", 1, 1))
    assert isinstance(out[0], lr.ChildRefused) and len(h.jobs.spawned) == spawned
    assert "w99.i1.c1.practice" not in run.children and h.wiring.counts["refused_restart"] == 1
