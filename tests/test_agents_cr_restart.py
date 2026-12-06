"""Stage 5.2 CR: the Agents page after a collector restart (docs/briefs/s5-2-cr-collector-restart.md, report
docs/briefs/s5-2-cr-report.md).

The cause found: the server works the page's rows out from the store with the rule code it imported at start; a step
that changed those rules (WN, 2026-11-30) was loaded by restarting the collector, while the server kept the old rules
until the app was reopened. These tests replay that shape with synthetic data only:

* the server's store link follows a restarted collector (old writer gone, a new one with a new pid writes different
  rows): no cache or connection to re-make;
* the health answer's `server_code` turns "stale" only when a NEW collector process appears AND the files this server
  loaded changed on disk; never while the same collector runs, never when it is merely away, and the files are hashed
  only at a restart (none in the steady state).

No real store, secret, collector or project file is touched: stores and "source files" live under tmp_path.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from helpers import make_app, wait_until

from core.agents import api
from core.agents.api import CollectorAnswer, CodeWatch
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

KEY = bytes(range(32))
NOW = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 0xC1)
HELPER = da.run_id("claude-code", 0xC1, "agent-cr-helper")


def at(seconds):
    return to_ts(NOW - timedelta(seconds=seconds))


# --- helpers ---------------------------------------------------------------------------------------------------------------
class Collector:
    """The collector as the server sees it through its channel client: a health() answer the test changes."""

    def __init__(self, pid=100, uptime=10.0):
        self.answer = self.up(pid, uptime)
        self.calls = 0

    @staticmethod
    def up(pid, uptime=10.0):
        return CollectorAnswer("ok", {"ok": True, "pid": pid, "uptime_s": uptime, "store": {"events": 1, "runs": 1},
                                      "live": {}}, 200)

    def health(self):
        self.calls += 1
        return self.answer


def agents_app(store_path, collector):
    config = api.AgentsConfig(KEY, store_path, collector, stream_poll_s=0.05, local_tz=timezone.utc,
                              load_agents_settings=lambda: da.demo_settings())
    return make_app(agents=config, clock=lambda: NOW)


def get(client, path):
    auth = api.sign_api_request(KEY, "GET", path)
    response = client.get(path, headers={"X-MC-Auth": auth})
    assert response.status_code == 200
    return response.json()


def rows_of(live):
    out = {}

    def walk(nodes):
        for node in nodes:
            out[node["run_id"]] = node
            walk(node.get("children", []))

    for group in live["groups"]:
        walk(group["runs"])
    return out


class Sources:
    """Synthetic "source files" of a checkout under tmp_path, and a stamp function that counts its calls."""

    def __init__(self, root: Path):
        self.root = root
        (root / "core" / "agents").mkdir(parents=True)
        self.rule = root / "core" / "agents" / "projections.py"
        self.other = root / "server.py"
        self.rule.write_text("GRACE = 600\n")
        self.other.write_text("# server\n")
        self.paths = [self.other, self.rule]
        self.stamps = 0

    def stamp(self, paths):
        self.stamps += 1
        return api.code_stamp(paths, self.root)

    def watch(self, server_age=1.0):
        """A watch whose stamp is `server_age` seconds old: by default younger than any collector the tests show first."""
        return CodeWatch(self.paths, api.code_stamp(self.paths, self.root), stamp=self.stamp, stamped_at=100.0,
                         mono=lambda: 100.0 + server_age)

    def merge(self):  # a step that changes the rule lands on disk (the WN merge)
        self.rule.write_text("GRACE = 600\nWAITING_KEEPS_OPEN = True\n")


@pytest.fixture
def sources(tmp_path):
    return Sources(tmp_path / "checkout")


# --- the friction replay: the store link follows a restarted collector -----------------------------------------------------
def test_friction_replay_store_rows_follow_new_collector(tmp_path):
    """Old collector: the session is idle, no background. It stops (its writer closes, health says down); a new collector
    process (new pid) opens the same store and writes the helper's background work. Within the bound the server's live
    answer shows the new row, with nothing re-made by hand: the server's link has no cache to go stale."""
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir()
    old = Store(path, Salt.fixed())
    old.append([da.started(RUN, at(600)), da.turn_ended(RUN, at(120)), da.status(RUN, at(119), "idle")])
    collector = Collector(pid=100)
    with TestClient(agents_app(path, collector)) as client:
        before = rows_of(get(client, "/api/agents/live?privacy=off"))
        assert before[RUN]["status"] == "idle" and before[RUN]["background"] is None
        old.close()  # the old collector is stopped
        collector.answer = CollectorAnswer("down")
        assert get(client, "/api/agents/health")["collector"] == "not_running"
        new = Store(path, Salt.fixed())  # the scheduled task starts a new collector process
        collector.answer = Collector.up(pid=200, uptime=1.0)
        new.append([da.bg_started(RUN, at(30), "other")])
        try:
            assert wait_until(lambda: rows_of(get(client, "/api/agents/live?privacy=off"))[RUN]["background"]
                              == "other", timeout=3.0)
            health = get(client, "/api/agents/health")
            assert health["collector"] == "running"
        finally:
            new.close()


def test_the_page_poll_alone_reaches_the_new_rows_without_a_notice(tmp_path):
    """The app polls live every 15 s whatever the stream does: a fresh read after the restart already has the new rows
    (two answers 0.6 s apart: the refresh floor is REFRESH_MIN_S), so the page cannot keep old rows past one poll."""
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir()
    store = Store(path, Salt.fixed())
    store.append([da.started(RUN, at(600)), da.status(RUN, at(119), "idle")])
    with TestClient(agents_app(path, Collector())) as client:
        assert RUN in rows_of(get(client, "/api/agents/live?privacy=off"))
        store.close()
        new = Store(path, Salt.fixed())
        try:
            new.append([da.started(HELPER, at(60), parent=RUN, link="subagent"), da.status(HELPER, at(50), "working")])
            assert wait_until(lambda: HELPER in rows_of(get(client, "/api/agents/live?privacy=off")), timeout=3.0)
        finally:
            new.close()


# --- the cause: a server on old code behind a collector on new code --------------------------------------------------------
def test_friction_replay_new_collector_on_new_code_makes_the_server_stale(tmp_path, sources):
    """The WN afternoon: the merge changes the rule on disk while both processes run; nothing is judged yet (the same
    collector). The collector is stopped and started again (a new pid): the server's code is now older than the disk's,
    and the health answer says so (the app restarts its sidecar on it)."""
    path = tmp_path / "events.sqlite3"
    Store(path, Salt.fixed()).close()
    collector = Collector(pid=100, uptime=50.0)
    with TestClient(agents_app(path, collector)) as client:
        client.app.state.agents_code_watch = sources.watch()
        assert get(client, "/api/agents/health")["server_code"] == "current"
        sources.merge()
        collector.answer = Collector.up(pid=100, uptime=60.0)
        assert get(client, "/api/agents/health")["server_code"] == "current"  # same collector: not judged
        collector.answer = CollectorAnswer("down")
        assert get(client, "/api/agents/health")["server_code"] == "current"  # away: not judged
        collector.answer = Collector.up(pid=200, uptime=2.0)
        assert get(client, "/api/agents/health")["server_code"] == "stale"
        collector.answer = Collector.up(pid=200, uptime=12.0)
        assert get(client, "/api/agents/health")["server_code"] == "stale"  # stays: this process can't load it
        assert sources.stamps == 1


def test_a_collector_away_longer_than_the_retry_window_then_back(tmp_path, sources):
    """Away for longer than the app's notice back-off (60 s of polls): every answer meanwhile says not_running and
    current; back on the same code it is current (one hash), back on new code it is stale."""
    path = tmp_path / "events.sqlite3"
    Store(path, Salt.fixed()).close()
    collector = Collector(pid=100)
    with TestClient(agents_app(path, collector)) as client:
        client.app.state.agents_code_watch = sources.watch()
        get(client, "/api/agents/health")
        collector.answer = CollectorAnswer("down")
        for _ in range(7):  # 70 s of the page's 10 s health poll
            health = get(client, "/api/agents/health")
            assert health["collector"] == "not_running" and health["server_code"] == "current"
        collector.answer = Collector.up(pid=300, uptime=1.0)
        assert get(client, "/api/agents/health")["server_code"] == "current"  # same code: no restart
        assert sources.stamps == 1
        sources.merge()
        collector.answer = CollectorAnswer("down")
        get(client, "/api/agents/health")
        collector.answer = Collector.up(pid=301, uptime=1.0)
        assert get(client, "/api/agents/health")["server_code"] == "stale"
        assert sources.stamps == 2


def test_steady_state_hashes_nothing(sources):
    """No restart, no work: 500 answers from the same collector (uptime growing) never hash a file, even with the
    files changed on disk (a merge without a collector restart is not judged)."""
    watch = sources.watch()
    sources.merge()
    for n in range(500):
        assert watch.seen(Collector.up(pid=100, uptime=10.0 + n)) == "current"
    assert sources.stamps == 0 and watch.checks == 0


def test_same_pid_with_uptime_gone_back_is_a_new_process(sources):
    watch = sources.watch()
    assert watch.seen(Collector.up(pid=100, uptime=900.0)) == "current"
    sources.merge()
    assert watch.seen(Collector.up(pid=100, uptime=899.0)) == "current"  # inside the slack: clock noise, not a restart
    assert sources.stamps == 0
    assert watch.seen(Collector.up(pid=100, uptime=3.0)) == "stale"  # the pid was reused by a new collector
    assert sources.stamps == 1


def test_an_answer_without_a_usable_identity_never_judges(sources):
    """Down, unverified, an error, an older collector without a pid, or a pid that is not a positive whole number:
    the identity stays as it was, and a later answer from the SAME collector is not a restart."""
    watch = sources.watch()
    watch.seen(Collector.up(pid=100))
    sources.merge()
    ok = Collector.up(pid=0).body
    for answer in (CollectorAnswer("down"), CollectorAnswer("unverified", status=200),
                   CollectorAnswer("error", {"pid": 555}, 500), CollectorAnswer("ok", {"ok": True}, 200),
                   CollectorAnswer("ok", {**ok, "pid": True}, 200), CollectorAnswer("ok", {**ok, "pid": -4}, 200),
                   CollectorAnswer("ok", {**ok, "pid": "200"}, 200), CollectorAnswer("ok", {**ok, "pid": 2.5}, 200),
                   CollectorAnswer("ok", None, 200), None):
        assert watch.seen(answer) == "current"
    assert watch.seen(Collector.up(pid=100, uptime=20.0)) == "current"
    assert sources.stamps == 0


def test_the_first_collector_seen_is_only_noted_when_it_is_older_than_the_server(sources):
    """A server started after the merge has the new code: a first collector that was already running is no restart."""
    sources.merge()
    watch = sources.watch(server_age=60.0)
    assert watch.seen(Collector.up(pid=100, uptime=600.0)) == "current"
    assert watch.seen(Collector.up(pid=100, uptime=610.0)) == "current"  # (later answers: the same collector)
    assert sources.stamps == 0


def test_a_first_collector_younger_than_the_server_is_judged(sources):
    """Review finding 1: the server never saw the old collector (it was down, or no page polled health), the merge
    landed, then a collector started: its uptime is shorter than the server's own, so it is judged once."""
    watch = sources.watch(server_age=3600.0)
    sources.merge()
    assert watch.seen(Collector.up(pid=100, uptime=30.0)) == "stale"
    assert sources.stamps == 1


def test_a_first_collector_younger_than_the_server_on_the_same_code_is_current(sources):
    watch = sources.watch(server_age=3600.0)
    assert watch.seen(Collector.up(pid=100, uptime=30.0)) == "current"
    assert watch.seen(Collector.up(pid=100, uptime=40.0)) == "current"
    assert sources.stamps == 1


def test_a_first_collector_within_the_slack_of_the_server_is_not_judged(sources):
    """Started together (the logon task starts both): a collector a few seconds younger is clock noise."""
    sources.merge()
    watch = sources.watch(server_age=12.0)
    assert watch.seen(Collector.up(pid=100, uptime=8.0)) == "current"
    assert sources.stamps == 0


def test_a_first_answer_without_uptime_is_not_judged(sources):
    sources.merge()
    watch = sources.watch(server_age=3600.0)
    answer = CollectorAnswer("ok", {"ok": True, "pid": 100}, 200)
    assert watch.seen(answer) == "current"
    assert sources.stamps == 0


def test_a_new_collector_on_the_same_code_is_current(sources):
    watch = sources.watch()
    watch.seen(Collector.up(pid=100))
    assert watch.seen(Collector.up(pid=101)) == "current"
    assert watch.seen(Collector.up(pid=102)) == "current"
    assert sources.stamps == 2 and not watch.stale


def test_a_failing_check_is_current_and_logs_the_type_only(sources, caplog):
    def broken(_paths):
        raise RuntimeError("C:\\secret\\path")

    watch = CodeWatch(sources.paths, "x", stamp=broken, stamped_at=0.0, mono=lambda: 1.0)
    watch.seen(Collector.up(pid=100))
    with caplog.at_level(logging.WARNING, logger=api.logger.name):
        assert watch.seen(Collector.up(pid=101)) == "current"
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text
    assert not watch.stale


def test_health_without_a_watch_says_current(tmp_path):
    view = api.AgentsView(None, clock=lambda: NOW)
    assert api.health(view, Collector())["server_code"] == "current"


def test_the_route_serves_the_default_watch_over_this_process(tmp_path):
    """The real wiring: a server makes a CodeWatch over the files it imported; the first answer is current."""
    path = tmp_path / "events.sqlite3"
    Store(path, Salt.fixed()).close()
    with TestClient(agents_app(path, Collector())) as client:
        watch = client.app.state.agents_code_watch
        assert isinstance(watch, CodeWatch)
        names = {p.relative_to(api.CODE_ROOT).as_posix() for p in watch.paths}
        assert {"server.py", "core/agents/api.py", "core/agents/projections.py", "core/agents/family.py"} <= names
        assert get(client, "/api/agents/health")["server_code"] == "current"


# --- the stamp and the loaded files ----------------------------------------------------------------------------------------
def test_code_stamp_follows_content_not_times(sources):
    first = api.code_stamp(sources.paths, sources.root)
    text = sources.rule.read_text()
    sources.rule.write_text(text)  # rewritten with the same content (a checkout that touches the file)
    assert api.code_stamp(sources.paths, sources.root) == first
    sources.merge()
    assert api.code_stamp(sources.paths, sources.root) != first
    sources.rule.unlink()
    assert api.code_stamp(sources.paths, sources.root) not in (first, api.code_stamp([sources.other], sources.root))


def test_code_stamp_sees_two_files_swap_contents(sources):
    """Two files swapping contents is a change (the stamp follows each file, not a pool of contents)."""
    first = api.code_stamp(sources.paths, sources.root)
    a, b = sources.rule.read_text(), sources.other.read_text()
    sources.rule.write_text(b)
    sources.other.write_text(a)
    assert api.code_stamp(sources.paths, sources.root) != first


def test_loaded_sources_keeps_this_checkouts_python_files_only(tmp_path):
    root = tmp_path / "repo"
    (root / "core").mkdir(parents=True)
    (root / ".venv" / "Lib").mkdir(parents=True)
    own = root / "core" / "rule.py"
    own.write_text("")
    venv = root / ".venv" / "Lib" / "thing.py"
    venv.write_text("")
    outside = tmp_path / "elsewhere.py"
    outside.write_text("")
    modules = {
        "rule": SimpleNamespace(__file__=str(own)),
        "rule_again": SimpleNamespace(__file__=str(own)),
        "venv": SimpleNamespace(__file__=str(venv)),
        "outside": SimpleNamespace(__file__=str(outside)),
        "compiled": SimpleNamespace(__file__=str(root / "core" / "native.pyd")),
        "builtin": SimpleNamespace(),
        "namespace": SimpleNamespace(__file__=None),
    }
    assert api.loaded_sources(modules, root) == [own.resolve()]


def test_the_health_answer_names_nothing(tmp_path, sources):
    """The new field is one fixed word: no path, hash or pid reaches the app."""
    path = tmp_path / "events.sqlite3"
    Store(path, Salt.fixed()).close()
    collector = Collector(pid=4242)
    with TestClient(agents_app(path, collector)) as client:
        client.app.state.agents_code_watch = sources.watch()
        get(client, "/api/agents/health")
        sources.merge()
        collector.answer = Collector.up(pid=4343)
        body = get(client, "/api/agents/health")
    assert body["server_code"] in api.SERVER_CODE_STATES
    text = json.dumps(body)
    assert "4343" not in text and "4242" not in text and str(sources.root.name) not in text
    assert sources.watch().loaded not in text
