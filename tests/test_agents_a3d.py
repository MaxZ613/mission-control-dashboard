"""Stage 3 A3d: the enterprise Claude install (%LOCALAPPDATA%\\Claude-3p): agent-mode session roots (one .claude each),
its Code-tab index and ~/.claude-desktop-lab's, the usage ledger (numbers only), kind claude-code-3p (API-billed), the
API's reported totals and instance row, and the read scope (every forbidden file planted, none opened).

Synthetic data only: every tree is under the test's temp folder (agents_a3d_fixtures), every home-like variable points
there, and the one collector started here runs on a temp tree with its own LOCALAPPDATA (agents_a2_fixtures)."""

import builtins
import io
import json
import os
import time
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a2_fixtures as a2
import agents_a3d_fixtures as f3
import agents_fixtures as fx
import pytest

from core.agents import api, collector, prices, projections, projects, schema
from core.agents.adapters import _fileio
from core.agents.adapters import claude_3p as c3
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters import claude_registry as reg
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
KIND = schema.AGENT_KIND_3P
SID = ["0000aaa1", "0000aaa2", "0000aaa3", "0000aaa4"]
SESS = [f"{n:08x}-3333-4333-8333-{n:012x}" for n in range(1, 6)]
VM_CWD = "/sessions/brave-otter/mnt/outputs"


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))
    return tmp_path


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


class Mono:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def base_of(tmp_path) -> Path:
    return tmp_path / "local" / "Claude-3p"


def transcript(tmp_path, salt, watch, **kw):
    def extra():
        return [ct.Root(r.path, r.key, KIND, r.chain) for r in watch.roots()]
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("root_touched", watch.touches)  # as the collector wires it
    return ct.ClaudeTranscriptAdapter(tmp_path / "home-claude", salt, extra_roots=extra, **kw)


def events(store, etype=None):
    return [e for e in store.iter_events() if etype is None or e["type"] == etype]


def junction(link: Path, target: Path) -> bool:
    """A directory junction (no admin rights needed, no child process); False where it cannot be made."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return os.path.lexists(link)


# --- 1. the root watch ------------------------------------------------------------------------------------------------------
def test_the_watch_finds_each_agent_mode_session_root_and_only_those(tmp_path):
    base = base_of(tmp_path)
    for sid in SID[:2]:
        f3.write_session(base, sid, SESS[0])
    (base / "local-agent-mode-sessions" / "not-hex-acct" / f3.ORG / SID[2] / ".claude").mkdir(parents=True)
    (base / "local-agent-mode-sessions" / f3.ACCT / f3.ORG / "NOTHEX12" / ".claude").mkdir(parents=True)
    (base / "local-agent-mode-sessions" / f3.ACCT / f3.ORG / SID[3]).mkdir(parents=True)  # no .claude inside
    (base / "local-agent-mode-sessions" / f3.ACCT / "skills-plugin").mkdir(parents=True)  # not an org
    watch = c3.RootWatch(base)
    roots = watch.roots()
    assert [r.rel for r in roots] == [f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{s}/.claude" for s in SID[:2]]
    assert all(r.key == "3p:" + r.rel and c3.SESSION_ROOT_RX.fullmatch(r.rel) for r in roots)
    assert [o.rel for o in watch.orgs()] == [f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}"]
    assert watch.stats.present == 1 and watch.stats.roots == 2 and c3.source_status(watch) == {
        "watched": 1, "present": 1, "sessions": 2, "skipped": 0}


def test_an_absent_install_is_absent_not_an_error(tmp_path):
    watch = c3.RootWatch(base_of(tmp_path))
    assert watch.roots() == [] and watch.orgs() == []
    assert watch.stats.base_absent == 1 and watch.stats.present == 0
    assert c3.source_status(watch) == {"watched": 1, "present": 0, "sessions": 0, "skipped": 0}
    assert c3.source_status(None) == {"watched": 0, "present": 0, "sessions": 0, "skipped": 0}


def test_the_watch_rescans_on_its_cadence_only_and_sees_roots_come_and_go(tmp_path):
    base, mono = base_of(tmp_path), Mono()
    f3.write_session(base, SID[0], SESS[0])
    watch = c3.RootWatch(base, rescan_s=30, mono=mono)
    assert len(watch.roots()) == 1 and watch.stats.rescans == 1
    gen = watch.generation
    f3.write_session(base, SID[1], SESS[1])
    mono.t += 29
    assert len(watch.roots()) == 1 and watch.stats.rescans == 1  # not yet: a listing every 30 s, not every poll
    mono.t += 2
    assert len(watch.roots()) == 2 and watch.stats.roots_added == 2 and watch.generation == gen + 1
    import shutil
    shutil.rmtree(base / "local-agent-mode-sessions" / f3.ACCT / f3.ORG / SID[0])
    watch.rescan_now()
    assert [r.rel.split("/")[3] for r in watch.roots()] == [SID[1]] and watch.stats.roots_dropped == 1


def test_more_roots_than_the_cap_keeps_the_newest_and_counts_the_rest(tmp_path):
    base = base_of(tmp_path)
    for i, sid in enumerate(SID):
        root = f3.session_root(base, sid)
        os.utime(root, ns=(10 ** 18 + i * 10 ** 9, 10 ** 18 + i * 10 ** 9))
    watch = c3.RootWatch(base, max_roots=2)
    assert [r.rel.split("/")[3] for r in watch.roots()] == SID[2:]  # the two newest, sorted by path
    assert watch.stats.roots_skipped == 2 and c3.source_status(watch)["skipped"] == 2


def test_a_junction_anywhere_on_the_chain_refuses_the_root(tmp_path):
    base = base_of(tmp_path)
    outside = tmp_path / "outside"
    fx.write_jsonl(fx.main_path(outside / ".claude", SESS[0]), fx.session_records(SESS[0]))
    org = f3.org_dir(base)
    if not junction(org / SID[0], outside):
        pytest.skip("directory junctions are not available here")
    watch = c3.RootWatch(base)
    assert watch.roots() == [] and watch.stats.links_refused >= 1


def test_a_junction_swapped_in_after_discovery_is_refused_before_any_open(tmp_path, salt, store, monkeypatch):
    base = base_of(tmp_path)
    f3.write_session(base, SID[0], SESS[0])
    watch = c3.RootWatch(base, rescan_s=10 ** 9)  # never rescans: the chain check alone must catch the swap
    adapter = transcript(tmp_path, salt, watch)
    assert len(watch.roots()) == 1
    session = f3.org_dir(base) / SID[0]
    session.rename(tmp_path / "moved")
    if not junction(session, tmp_path / "moved"):
        pytest.skip("directory junctions are not available here")
    opened = []
    real = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda p: opened.append(str(p)) or real(p))
    ingest_once(adapter, store, force_flush=True)
    assert opened == [] and events(store) == []
    assert adapter.stats.roots_refused >= 1


# --- 2. transcripts: kind, ids, cursors, projects ---------------------------------------------------------------------------
def test_agent_mode_transcripts_are_runs_of_the_enterprise_kind_billed_by_api(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_session(base, SID[0], SESS[0])
    ingest_once(transcript(tmp_path, salt, c3.RootWatch(base)), store, force_flush=True)
    stored = events(store)
    assert stored and {e["agent"]["kind"] for e in stored} == {KIND}
    assert {e["run_id"] for e in stored} == {schema.make_run_id(KIND, SESS[0])}
    usage = events(store, "usage")
    assert usage and {u["data"]["billing"] for u in usage} == {"api"}
    assert prices.DEFAULT_BILLING[KIND] == "api"


def test_the_same_session_under_home_and_an_agent_mode_root_are_two_runs_with_distinct_cursors(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_session(base, SID[0], SESS[0])
    f3.write_session(base, SID[1], SESS[0])  # the same file name and project under a second root
    fx.write_jsonl(fx.main_path(tmp_path / "home-claude", SESS[0]), fx.session_records(SESS[0]))
    adapter = transcript(tmp_path, salt, c3.RootWatch(base))
    ingest_once(adapter, store, force_flush=True)
    rel = f"projects/{fx.PROJECT}/{SESS[0]}.jsonl"
    main_id = salt.cursor_id(f"claude.transcript:{rel}")  # the home root's ids are exactly what they were
    extra = {salt.cursor_id(f"claude.transcript:3p:local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{s}/.claude:{rel}")
             for s in SID[:2]}
    assert store.get_cursor(main_id) is not None and all(store.get_cursor(c) is not None for c in extra)
    assert len(extra | {main_id}) == 3
    runs = {(e["agent"]["kind"], e["run_id"]) for e in events(store, "run.started")}
    assert runs == {("claude-code", schema.make_run_id("claude-code", SESS[0])),
                    (KIND, schema.make_run_id(KIND, SESS[0]))}
    usage = events(store, "usage")
    assert len({u["event_id"] for u in usage if u["agent"]["kind"] == KIND}) == \
        len([u for u in usage if u["agent"]["kind"] == "claude-code"])  # the two roots' copies collapse to one run


def test_a_restart_reads_nothing_twice_and_a_new_line_once(tmp_path, salt, store):
    base = base_of(tmp_path)
    root = f3.write_session(base, SID[0], SESS[0])
    ingest_once(transcript(tmp_path, salt, c3.RootWatch(base)), store, force_flush=True)
    count = store.count()
    again = ingest_once(transcript(tmp_path, salt, c3.RootWatch(base)), store, force_flush=True)
    assert again.inserted == 0 and store.count() == count
    fx.append_jsonl(fx.main_path(root, SESS[0]), [fx.assistant(90, 90, "msg_a3d_new", session=SESS[0])])
    ingest_once(transcript(tmp_path, salt, c3.RootWatch(base)), store, force_flush=True)
    assert store.count() > count


def test_a_vm_cwd_gives_no_project_and_no_suggestion_but_a_host_path_does(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_session(base, SID[0], SESS[0], cwd=VM_CWD)
    f3.write_session(base, SID[1], SESS[1], cwd="C:\\Users\\someone\\work\\Real Project")
    seen = []
    adapter = transcript(tmp_path, salt, c3.RootWatch(base), suggest=lambda h, cwd: seen.append(cwd))
    ingest_once(adapter, store, force_flush=True)
    labels = {e["run_id"]: e["data"].get("project_label") for e in events(store, "run.started")}
    assert labels[schema.make_run_id(KIND, SESS[0])] is None
    assert labels[schema.make_run_id(KIND, SESS[1])] == salt.hash(projects.project_key("C:\\Users\\someone\\work\\Real Project"))
    assert VM_CWD not in seen and adapter.stats.project_vm >= 1
    assert VM_CWD not in json.dumps(events(store))


@pytest.mark.parametrize("path, host", [("C:\\x", True), ("c:/x", True), ("\\\\srv\\share\\x", True), ("//srv/share", True),
                                        ("/sessions/a/b", False), ("/home/someone", False), ("x\\y", False), ("", False),
                                        (None, False), (7, False)])
def test_host_path(path, host):
    assert projects.host_path(path) is host


def test_a_root_that_disappears_is_forgotten(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    f3.write_session(base, SID[0], SESS[0])
    watch = c3.RootWatch(base, mono=mono)
    adapter = transcript(tmp_path, salt, watch)
    ingest_once(adapter, store, force_flush=True)
    assert adapter._seen
    import shutil
    shutil.rmtree(f3.org_dir(base) / SID[0])
    mono.t += 31
    ingest_once(adapter, store, force_flush=True)
    assert not any("3p:" in k for k in adapter._seen)


# --- 3. the registry, one adapter per root ----------------------------------------------------------------------------------
def multi(tmp_path, salt, watch, live):
    main = reg.ClaudeRegistryAdapter(tmp_path / "home-claude", salt, clock=lambda: NOW, liveness=live)
    return c3.MultiRootRegistry(main, watch, lambda root: reg.ClaudeRegistryAdapter(
        root.path, salt, clock=lambda: NOW, liveness=live, agent_kind=KIND, root_key=root.key, chain=root.chain))


def test_each_session_root_has_its_own_registry_of_the_enterprise_kind(tmp_path, salt, store):
    base = base_of(tmp_path)
    for i, sid in enumerate(SID[:2]):
        a2.write_registry(f3.session_root(base, sid), 4242, SESS[i])  # the same pid in two roots (two VMs)
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    registry = multi(tmp_path, salt, c3.RootWatch(base), live)
    ingest_once(registry, store)
    status = events(store, "run.status")
    assert {(e["agent"]["kind"], e["run_id"]) for e in status} == {(KIND, schema.make_run_id(KIND, s)) for s in SESS[:2]}
    assert len(registry.live_run_ids) == 2 and len(registry.children) == 2
    counts = registry.stats.as_counts()
    assert counts["roots.roots"] == 2 and all(isinstance(v, int) for v in counts.values())


def test_a_removed_root_ends_its_live_runs_and_is_then_dropped(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono), live)
    ingest_once(registry, store)
    assert registry.live_run_ids
    import shutil
    shutil.rmtree(f3.org_dir(base) / SID[0])
    mono.t += 31
    ingest_once(registry, store)  # the first miss while the process lives: kept (S1), the adapter waits in _gone
    assert registry._gone and registry.live_run_ids
    ingest_once(registry, store)  # the second miss ends the run; then the adapter is dropped
    assert not registry.children and not registry._gone and not registry.live_run_ids
    ended = events(store, "run.ended")
    assert [e["run_id"] for e in ended] == [schema.make_run_id(KIND, SESS[0])]


def test_the_main_registry_ids_are_unchanged_by_the_extra_roots(tmp_path, salt):
    plain = reg.ClaudeRegistryAdapter(tmp_path / "home-claude", salt)
    keyed = reg.ClaudeRegistryAdapter(tmp_path / "x", salt, agent_kind=KIND, root_key="3p:a/b")
    assert plain._keyed("1.json") != keyed._keyed("1.json")
    assert plain.agent_kind == "claude-code"


# --- 4. the session index: agent mode, Claude-3p's Code tab, .claude-desktop-lab ---------------------------------------------
def index_adapter(tmp_path, salt, watch, lab=None):
    """The desktop-index adapter exactly as the collector builds it (its extra roots, kinds and instance marks), with
    the wall clock 10 s ahead so the files a test has just written are not "racy"."""
    import time
    adapters, _ = collector.build_claude_adapters(tmp_path / "home-claude", tmp_path / "cdata", salt, titles=None,
                                                  suggest=None, base_3p=base_of(tmp_path), lab=lab)
    adapter = adapters["claude.desktop-index"]
    roots = [r if r.orgs is None else di.IndexRoot(r.key, r.base, r.layout, r.agent_kind, orgs=watch.orgs,
                                                     instance=r.instance) for r in adapter.extra_roots]
    return di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: time.time() + 10,
                                        extra_roots=roots)


def test_the_three_extra_index_roots_give_enterprise_run_info(tmp_path, salt, store):
    base, lab = base_of(tmp_path), tmp_path / "lab"
    f3.write_index(base, 1, SESS[0])
    f3.write_code_tab(base, 2, SESS[1])
    f3.write_code_tab(lab, 3, SESS[2])
    a2.write_desktop(tmp_path / "cdata", 4, SESS[3])  # the main Claude-Data index: claude-code, no mark
    ingest_once(index_adapter(tmp_path, salt, c3.RootWatch(base), lab), store)
    info = {e["run_id"]: (e["agent"]["kind"], e["data"].get("instance")) for e in events(store, "run.info")}
    assert info == {
        schema.make_run_id(KIND, SESS[0]): (KIND, "enterprise"),  # agent mode: its transcript is under its own root
        # Code tab: the transcript is in the shared ~/.claude, so the run id is claude-code's and the entry marks it
        schema.make_run_id("claude-code", SESS[1]): ("claude-code", "enterprise"),
        schema.make_run_id("claude-code", SESS[2]): ("claude-code", "enterprise"),
        schema.make_run_id("claude-code", SESS[3]): ("claude-code", None)}


def test_an_instance_field_in_the_file_is_never_read(tmp_path, salt, store):
    a2.write_desktop(tmp_path / "cdata", 4, SESS[3], instance="enterprise")  # planted in a main-app entry
    ingest_once(index_adapter(tmp_path, salt, c3.RootWatch(base_of(tmp_path))), store)
    assert [e["data"].get("instance") for e in events(store, "run.info")] == [None]


def ingest_all(tmp_path, salt, path, *, lab=None):
    """Every Claude adapter as the collector builds it, over the temp trees, into the store at `path`."""
    adapters, _ = collector.build_claude_adapters(tmp_path / "home-claude", tmp_path / "cdata", salt, titles=None,
                                                  suggest=None, base_3p=base_of(tmp_path), lab=lab)
    adapters["claude.desktop-index"] = index_adapter(tmp_path, salt, c3.RootWatch(base_of(tmp_path)), lab)
    with Store(path, salt) as s:
        for adapter in adapters.values():
            ingest_once(adapter, s, force_flush=True)


def test_a_home_transcript_named_only_by_an_enterprise_code_tab_entry_is_served_as_enterprise(tmp_path, salt):
    home = tmp_path / "home-claude"
    fx.write_jsonl(fx.main_path(home, SESS[0]), fx.session_records(SESS[0]))  # the enterprise Code-tab session
    fx.write_jsonl(fx.main_path(home, SESS[1]), json.loads(json.dumps(fx.session_records(SESS[1], base=500))
                                                       .replace("msg_01", "msg_02").replace("req_011C", "req_011D")))
    f3.write_code_tab(base_of(tmp_path), 1, SESS[0])
    a2.write_desktop(tmp_path / "cdata", 2, SESS[1])
    path = tmp_path / "events.sqlite3"
    ingest_all(tmp_path, salt, path)
    with Store(path, salt) as s:
        kinds = {e["agent"]["kind"] for e in s.iter_events()}
    assert kinds == {"claude-code"}  # nothing is decided at ingest: the run ids stay the transcript's
    view = view_for(path, tmp_path)
    today = api.usage(view, "off", NOW + timedelta(days=0))["windows"]["week"]["kinds"]
    assert set(today) == {"claude-code", KIND} and today["claude-code"]["input"] == today[KIND]["input"]
    assert today[KIND]["cost"]["label"] == "estimate (API list price)"
    assert today["claude-code"]["cost"]["label"] == "estimate (subscription)"
    state = view.state()
    assert api.view_kind(state, schema.make_run_id("claude-code", SESS[0]), "claude-code") == KIND
    assert api.view_kind(state, schema.make_run_id("claude-code", SESS[1]), "claude-code") == "claude-code"
    assert api.view_kind(state, schema.make_run_id("claude-code", SESS[0], fx.AGENT), "claude-code") == "claude-code"


def test_the_mark_reaches_subagents_and_survives_the_entry_going_away(tmp_path, salt):
    home = tmp_path / "home-claude"
    fx.build_tree(home)  # fx.SESSION with a subagent (fx.AGENT)
    entry = f3.write_code_tab(base_of(tmp_path), 1, fx.SESSION)
    path = tmp_path / "events.sqlite3"
    ingest_all(tmp_path, salt, path)
    entry.unlink()  # the user deletes the session in the enterprise app
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION)  # and an unmarked entry names it later
    ingest_all(tmp_path, salt, path)
    view = view_for(path, tmp_path)  # a fresh view: rebuilt from the store alone
    view.refresh()
    state = view.state()
    main, sub = schema.make_run_id("claude-code", fx.SESSION), schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
    assert main in state.enterprise
    assert api.view_kind(state, main, "claude-code") == KIND and api.view_kind(state, sub, "claude-code") == KIND
    week = api.usage(view, "off", NOW)["windows"]["week"]["kinds"]
    assert KIND in week  # (fx.build_tree's second session, SESSION2, is unmarked: it stays claude-code)


def test_view_kind_leaves_other_kinds_and_stops_on_a_parent_cycle():
    state = api._State()
    state.enterprise.add("e")
    state.meta.update({"a": {"parent": "b"}, "b": {"parent": "a"}, "c": {"parent": "e"}})
    assert api.view_kind(state, "a", "claude-code") == "claude-code"  # a cycle ends, unmarked
    assert api.view_kind(state, "c", "claude-code") == KIND
    assert api.view_kind(state, "e", "antigravity") == "antigravity"
    assert api.view_kind(state, "e", "planted") == "other"


@pytest.mark.parametrize("rel, layout, ok", [
    (f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{a2.desktop_id(1)}.json", "agent-mode", True),
    (f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/memory/{a2.desktop_id(1)}.json", "agent-mode", False),
    (f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{SID[0]}/{a2.desktop_id(1)}.json", "agent-mode", False),
    (f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/config.json", "agent-mode", False),
    (f"claude-code-sessions/a/b/{a2.desktop_id(1)}.json", "code-tab", True),
    (f"claude-code-sessions/../b/{a2.desktop_id(1)}.json", "code-tab", False),
    (f"ccd-session-secrets/{a2.desktop_id(1)}.json", "code-tab", False),
])
def test_index_scope_rules_are_fullmatches(rel, layout, ok):
    root = di.IndexRoot("k", Path("."), layout, KIND)
    assert di.scope_ok(rel, root) is ok


def test_an_index_cwd_in_the_vm_suggests_nothing(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_index(base, 1, SESS[0], cwd=VM_CWD)
    f3.write_index(base, 2, SESS[1], cwd="D:\\work\\Host Project")
    seen = []
    import time
    adapter = di.ClaudeDesktopIndexAdapter(
        tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: time.time() + 10, suggest=lambda h, cwd: seen.append(cwd),
        extra_roots=[di.IndexRoot("3p:agent-mode", base, "agent-mode", KIND, orgs=c3.RootWatch(base).orgs)])
    ingest_once(adapter, store)
    assert VM_CWD not in seen and "D:\\work\\Host Project" in seen


# --- 5. the usage ledger: numbers only ---------------------------------------------------------------------------------------
def ledger(tmp_path, salt, **kw):
    return c3.UsageLedgerAdapter(c3.RootWatch(base_of(tmp_path)), salt, clock=lambda: NOW, **kw)


def test_one_event_per_line_with_numbers_only_summed_over_models(tmp_path, salt, store, caplog):
    caplog.set_level("DEBUG")
    two = {"anthropic/claude-canary-secret-model-a": {"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 30,
                                                      "cacheWriteTokens": 4, "cacheWrite1hTokens": 1,
                                                      "webSearchRequests": 0},
           "vendor/CanaryOther[1m]": {"inputTokens": 5, "outputTokens": 1, "cacheReadTokens": 0,
                                      "cacheWriteTokens": 0, "webSearchRequests": 2}}
    f3.write_ledger(base_of(tmp_path), "2026-11-17", [f3.ledger_line(NOW_MS - 60_000),
                                                      f3.ledger_line(NOW_MS - 30_000, models=two, error=True)])
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    got = sorted(events(store, "usage.reported"), key=lambda e: e["ts"])
    assert [e["data"] for e in got] == [
        {"input": 100, "output": 20, "cache_read": 300, "cache_write": 40, "cache_write_1h": 10, "web_search": 1,
         "models": 1, "error": False, "cost_basis": "unknown", "billing": "api"},
        {"input": 15, "output": 3, "cache_read": 30, "cache_write": 4, "cache_write_1h": 1, "web_search": 2,
         "models": 2, "error": True, "cost_basis": "unknown", "billing": "api"}]
    assert {e["agent"]["kind"] for e in got} == {KIND} and {e["source"]["kind"] for e in got} == {"claude.usage-ledger"}
    org = f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}"
    assert {e["run_id"] for e in got} == {adapter.run_id(org)}
    dump = json.dumps(events(store)) + caplog.text
    for marker in f3.LEDGER_CANARIES + ("anthropic/", "vendor/", "local_0000", "Read"):
        assert marker not in dump


def test_a_cost_is_kept_only_when_every_model_reports_one(tmp_path, salt, store):
    def model(basis, usd):
        return {"inputTokens": 1, "outputTokens": 1, "cacheReadTokens": 0, "cacheWriteTokens": 0,
                "cost": {"basis": basis, "usd": usd}}
    lines = [f3.ledger_line(NOW_MS - 5000, models={"a/x": model("reported", 0.25), "b/y": model("Billed", 0.5)}),
             f3.ledger_line(NOW_MS - 4000, models={"a/x": model("reported", 0.25), "b/y": model("estimate", 0.5)}),
             f3.ledger_line(NOW_MS - 3000, models={"a/x": model("reported", float("nan"))}),
             f3.ledger_line(NOW_MS - 2000, models={"a/x": model("reported", -1)}),
             f3.ledger_line(NOW_MS - 1000, models={"a/x": model("reported", True)})]
    f3.write_ledger(base_of(tmp_path), "2026-11-17", [json.dumps(lines[0]), json.dumps(lines[1]),
                                                      json.dumps(lines[2]), json.dumps(lines[3]),
                                                      json.dumps(lines[4])])
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    got = [e["data"] for e in sorted(events(store, "usage.reported"), key=lambda e: e["ts"])]
    assert got[0]["cost_usd"] == 0.75 and got[0]["cost_basis"] == "reported"
    assert all("cost_usd" not in d and d["cost_basis"] == "unknown" for d in got[1:])
    assert adapter.stats.malformed_lines == 1  # the NaN line is not JSON the reader accepts
    assert adapter.stats.reported_cost_lines == 1 and adapter.stats.cost_basis_other >= 3


@pytest.mark.parametrize("line, counter", [
    ("{not json", "malformed_lines"),
    ("[1, 2]", "malformed_lines"),
    (json.dumps({"v": 1, "ts": "yesterday", "models": {"a/x": {}}}), "bad_lines"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {}}), "bad_lines"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {"a/x": {"inputTokens": 1, "outputTokens": 1}}}), "bad_numbers"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {"a/x": {"inputTokens": -1, "outputTokens": 1, "cacheReadTokens": 0,
                                                          "cacheWriteTokens": 0}}}), "bad_numbers"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {"a/x": {"inputTokens": "12", "outputTokens": 1, "cacheReadTokens": 0,
                                                          "cacheWriteTokens": 0}}}), "bad_numbers"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {"a/x": {"inputTokens": 1, "outputTokens": 1, "cacheReadTokens": 0}}}),
     "bad_numbers"),
    (json.dumps({"v": 1, "ts": NOW_MS, "models": {"a/x": 7}}), "bad_numbers"),
    ('{"v": 1, "ts": ' + str(NOW_MS) + ', "pad": "' + "x" * (70 * 1024) + '"}', "oversized_lines"),
])
def test_a_bad_line_is_skipped_and_counted_and_the_rest_are_read(tmp_path, salt, store, line, counter):
    f3.write_ledger(base_of(tmp_path), "2026-11-17", [line, f3.ledger_line(NOW_MS - 1000)])
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    assert len(events(store, "usage.reported")) == 1 and getattr(adapter.stats, counter) == 1


def test_cache_write_falls_back_to_its_lifetimes_and_a_1h_share_over_the_total_is_dropped(tmp_path, salt):
    stats = c3.LedgerStats()
    rec = {"v": 2, "ts": NOW_MS, "extra": 1, "models": {"a/x": {"inputTokens": 1, "outputTokens": 1, "cacheReadTokens": 0,
                                                              "cacheWrite5mTokens": 3, "cacheWrite1hTokens": 2}}}
    assert c3.parse_line(rec, stats)[1]["cache_write"] == 5 and stats.other_version == 1 and stats.dropped_fields == 1
    rec["models"]["a/x"].update(cacheWriteTokens=1, cacheWrite1hTokens=9)
    data = c3.parse_line(rec, stats)[1]
    assert data["cache_write"] == 1 and "cache_write_1h" not in data
    assert c3.parse_line({"v": 1, "ts": NOW_MS, "models": {f"m{i}": {} for i in range(65)}}, stats) is None


def test_a_partial_last_line_waits_and_a_restart_or_wipe_reads_nothing_twice(tmp_path, salt, store):
    base = base_of(tmp_path)
    path = f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000)])
    with path.open("ab") as handle:
        handle.write(json.dumps(f3.ledger_line(NOW_MS - 2000)).encode()[:40])  # half written
    ingest_once(ledger(tmp_path, salt), store)
    assert len(events(store, "usage.reported")) == 1
    f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000), f3.ledger_line(NOW_MS - 2000)])
    ingest_once(ledger(tmp_path, salt), store)  # a new adapter: the stored cursor decides
    assert len(events(store, "usage.reported")) == 2
    again = ingest_once(ledger(tmp_path, salt), store)
    assert again.events == 0
    store.wipe()
    assert events(store) == []
    after = ingest_once(ledger(tmp_path, salt), store)
    assert after.inserted == 0 and events(store) == []  # cursors survive a wipe: what was wiped stays wiped


def test_an_unchanged_ledger_is_not_opened_again(tmp_path, salt, store, monkeypatch):
    f3.write_ledger(base_of(tmp_path), "2026-11-17", [f3.ledger_line(NOW_MS - 3000)])
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    opened = []
    real = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda p: opened.append(p) or real(p))
    ingest_once(adapter, store)
    ingest_once(c3.UsageLedgerAdapter(adapter.watch, salt, clock=lambda: NOW), store)  # the cursor says unchanged
    assert opened == []


def test_large_and_hardlinked_ledgers_are_skipped(tmp_path, salt, store):
    path = f3.write_ledger(base_of(tmp_path), "2026-11-16", [f3.ledger_line(NOW_MS - 3000)] * 50)
    adapter = ledger(tmp_path, salt, max_bytes=100)
    ingest_once(adapter, store)
    assert adapter.stats.skipped_large == 1 and events(store) == []
    os.link(path, tmp_path / "hard.ndjson")
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    assert adapter.stats.hardlinked == 1 and events(store) == []


def test_two_orgs_have_two_ledger_runs(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000)])
    f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000)], org="0f1e2d3d")
    ingest_once(ledger(tmp_path, salt), store)
    assert len({e["run_id"] for e in events(store, "usage.reported")}) == 2


def test_the_ledger_pseudo_run_never_reaches_the_board(tmp_path, salt):
    assert "usage.reported" in projections.IGNORED_TYPES
    event = schema.build_event("usage.reported", agent_kind=KIND, native_key="k:1:x", ts=to_ts(NOW),
                               observed_ts=to_ts(NOW), run_id=schema.make_run_id(KIND, "usage-ledger:x"),
                               data={"input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "models": 1,
                                     "cost_basis": "unknown", "billing": "api"},
                               source_kind="claude.usage-ledger", adapter_version="1.0.0", attribution="record",
                               cursor="h:0123456789abcdef", redaction_version="1")
    tracker = projections.StatusTracker().feed([event])
    assert tracker.snapshot(NOW) == {}


# --- 6. the read scope: every forbidden file planted, none opened ------------------------------------------------------------
@pytest.fixture
def recorder(monkeypatch):
    seen = {"opened": [], "listed": []}
    norm = lambda p: os.fsdecode(p).replace("\\", "/")  # noqa: E731
    real_open, real_io_open, real_os_open, real_scandir = builtins.open, io.open, os.open, os.scandir
    real_shared, real_path_open = _fileio.open_shared_read, Path.open

    def wrap(fn):
        def inner(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                seen["opened"].append(norm(file))
            return fn(file, *args, **kwargs)
        return inner

    def scandir(path="."):
        seen["listed"].append(norm(path))
        return real_scandir(path)

    monkeypatch.setattr(builtins, "open", wrap(real_open))
    monkeypatch.setattr(io, "open", wrap(real_io_open))
    monkeypatch.setattr(os, "open", wrap(real_os_open))
    monkeypatch.setattr(_fileio, "open_shared_read", wrap(real_shared))
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (seen["opened"].append(norm(self)), real_path_open(self, *a, **k))[1])
    monkeypatch.setattr(os, "scandir", scandir)
    return seen


FORBIDDEN_RX = re.compile(r"ccd-session-secrets|audit\.jsonl|host-cwd|/outputs|/uploads|uploads-tmp|/memory|/backups|"
                          r"/plugins|\.key$|tool-results|cowork_account_settings|scheduled-tasks|session-load-order|"
                          r"config\.json|claude-code/|claude-code-vm|notes\.txt|\.bak$")


def test_every_forbidden_file_is_left_unopened_and_unlisted(tmp_path, salt, recorder):
    base, lab = base_of(tmp_path), tmp_path / "lab"
    f3.write_session(base, SID[0], SESS[0])
    a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    f3.write_index(base, 1, SESS[0])
    f3.write_code_tab(lab, 2, SESS[1])
    f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 1000)])
    planted = f3.plant_forbidden(base, SID[0])
    recorder["opened"].clear()  # the fixture's own writes above are not the adapters' reads
    recorder["listed"].clear()
    home = tmp_path / "home-claude"
    adapters, watch = collector.build_claude_adapters(home, tmp_path / "cdata", salt, titles=None, suggest=None,
                                                      base_3p=base, lab=lab)
    with Store(":memory:", salt) as s:
        for adapter in adapters.values():
            ingest_once(adapter, s, force_flush=True)
        kinds = {e["type"] for e in s.iter_events()}
        dump = "\n".join(body for (body,) in s._conn.execute("SELECT body FROM events"))
    assert {"run.started", "usage", "run.info", "usage.reported", "run.status"} <= kinds
    assert f3.FORBIDDEN_TEXT not in dump
    touched = [p for p in recorder["opened"] if p.startswith(str(tmp_path).replace("\\", "/"))]
    assert touched and not [p for p in touched if FORBIDDEN_RX.search(p)]
    for path in planted:
        assert str(path).replace("\\", "/") not in touched
    listed = [p for p in recorder["listed"] if p.startswith(str(base).replace("\\", "/"))]
    assert not [p for p in listed if FORBIDDEN_RX.search(p) and not p.endswith("/projects")]
    org = str(f3.org_dir(base)).replace("\\", "/")
    for p in listed:  # the session folder itself is never listed: only its .claude is stat'ed
        assert p != f"{org}/{SID[0]}"


def test_nothing_is_written_under_the_watched_trees(tmp_path, salt):
    base, lab = base_of(tmp_path), tmp_path / "lab"
    f3.write_session(base, SID[0], SESS[0])
    f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 1000)])
    f3.write_code_tab(lab, 2, SESS[1])

    def snapshot():
        return {(str(p), p.stat().st_size, p.stat().st_mtime_ns) for root in (base, lab) for p in Path(root).rglob("*")}
    before = snapshot()
    adapters, _ = collector.build_claude_adapters(tmp_path / "home-claude", tmp_path / "cdata", salt, titles=None,
                                                  suggest=None, base_3p=base, lab=lab)
    with Store(":memory:", salt) as s:
        for adapter in adapters.values():
            ingest_once(adapter, s, force_flush=True)
    assert snapshot() == before


# --- 7. the collector wiring ------------------------------------------------------------------------------------------------
def test_the_paths_come_from_flags_or_the_environment_never_the_real_home(tmp_path):
    args = collector.parse_args([], {"LOCALAPPDATA": str(tmp_path)})
    assert collector.enterprise_dir(args, str(tmp_path)) == tmp_path / "Claude-3p"
    assert collector.enterprise_dir(args, None) is None
    assert collector.lab_dir(args, {"USERPROFILE": str(tmp_path)}) == tmp_path / ".claude-desktop-lab"
    assert collector.lab_dir(args, {}) is None
    flagged = collector.parse_args(["--claude-3p-dir", str(tmp_path / "a"), "--claude-lab-dir", str(tmp_path / "b")], {})
    assert collector.enterprise_dir(flagged, None) == tmp_path / "a"
    assert collector.lab_dir(flagged, {}) == tmp_path / "b"


def test_without_a_claude_3p_path_only_the_home_adapters_are_built(tmp_path, salt):
    adapters, watch = collector.build_claude_adapters(tmp_path / "h", tmp_path / "cdata", salt, titles=None, suggest=None,
                                                      base_3p=None, lab=None)
    assert watch is None and "claude.usage-ledger" not in adapters
    assert isinstance(adapters["claude.registry"], reg.ClaudeRegistryAdapter)


def test_the_collector_snapshot_reports_the_instance_as_numbers(tmp_path):
    base = base_of(tmp_path)
    f3.session_root(base, SID[0])
    watch = c3.RootWatch(base)
    watch.roots()
    status = c3.source_status(watch)
    assert all(type(v) is int for v in status.values())


# --- 8. the API: reported totals, the label, no jump link, the instance row ------------------------------------------------
def view_for(path, tmp_path):
    return api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc,
                          **api.a6_pricing(billing_path=tmp_path / "billing.json"))


def reported_event(n, minutes, *, usd=None, run=None):
    data = {"input": 1000 * n, "output": 100 * n, "cache_read": 0, "cache_write": 0, "models": 1,
            "cost_basis": "reported" if usd is not None else "unknown", "billing": "api"}
    if usd is not None:
        data["cost_usd"] = usd
    ts = to_ts(NOW - timedelta(minutes=minutes))
    return schema.build_event("usage.reported", agent_kind=KIND, native_key=f"k:{n}:{minutes}", ts=ts, observed_ts=ts,
                              run_id=run or schema.make_run_id(KIND, "usage-ledger:h:0123456789abcdef"), data=data,
                              source_kind="claude.usage-ledger", adapter_version="1.0.0", attribution="record",
                              cursor="h:0123456789abcdef", redaction_version="1")


def test_usage_serves_the_reported_total_beside_never_inside_the_estimate(tmp_path):
    run = da.run_id(KIND, 1)
    evs = [da.started(run, to_ts(NOW - timedelta(minutes=50)), kind=KIND),
           da.usage(run, to_ts(NOW - timedelta(minutes=40)), 1, kind=KIND, billing="api"),
           reported_event(1, 30, usd=0.5), reported_event(2, 60 * 24 * 3, usd=1.25), reported_event(3, 20)]
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append(evs)
    result = api.usage(view_for(path, tmp_path), "off", NOW)["windows"]
    today, week = result["today"], result["week"]
    assert today["reported"][KIND]["input"] == 4000 and week["reported"][KIND]["input"] == 6000
    assert today["kinds"][KIND]["input"] == 100  # the estimate is the transcript's own usage only
    assert today["reported"][KIND]["cost"]["label"] == api.REPORTED_LABEL
    assert today["kinds"][KIND]["cost"]["label"] == api.COST_LABELS[KIND]


def _board_rows(obj):
    """Every run row of a live or attention answer (the dicts with a status or a reason)."""
    if isinstance(obj, dict):
        if "run_id" in obj and ("status" in obj or "reason" in obj):
            yield obj
        for v in obj.values():
            yield from _board_rows(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _board_rows(v)


@pytest.mark.parametrize("kind, marked, served, jump", [
    (KIND, False, KIND, False),  # agent mode: no jump link (untested with the desktop app)
    ("claude-code", True, KIND, True),  # an enterprise Code-tab session: the link works (user-tested 2026-11-17)
    ("claude-code", False, "claude-code", True)])
def test_the_board_serves_the_enterprise_kind_and_the_jump_link_by_stored_kind(tmp_path, kind, marked, served, jump):
    run = da.run_id(kind, 1)
    info = da.info(run, to_ts(NOW - timedelta(minutes=4)), da.demo_desktop_id(1), kind=kind)
    if marked:
        info = schema.build_event("run.info", agent_kind=kind, native_key=f"{run}:m", ts=info["ts"],
                                  observed_ts=info["ts"], run_id=run, data=dict(info["data"], instance="enterprise"),
                                  source_kind="claude.desktop-index", adapter_version="1.2.0", attribution="record",
                                  cursor="h:0123456789abcdef", redaction_version="1")
    evs = [da.started(run, to_ts(NOW - timedelta(minutes=5)), kind=kind),
           da.status(run, to_ts(NOW - timedelta(minutes=4)), "waiting_approval", kind=kind),
           info, reported_event(1, 3)]
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append(evs)
    view = view_for(path, tmp_path)
    board = list(_board_rows(api.live(view, "off", NOW))) + list(_board_rows(api.attention(view, "off", NOW)))
    # (B6b: the live answer's tree serves the run as a node too, with the same kind and jump link)
    assert len(board) == 3 and {r["run_id"] for r in board} == {run}  # the ledger's pseudo run is on none
    assert {r["kind"] for r in board} == {served}
    assert {r["desktop_id"] for r in board} == ({da.demo_desktop_id(1)} if jump else {None})


class FakeCollector:
    def __init__(self, body):
        self.body = body

    def health(self):
        return api.CollectorAnswer("ok", self.body)


@pytest.mark.parametrize("raw, served", [
    ({"watched": 1, "present": 1, "sessions": 3, "skipped": 0}, {"state": "watching", "sessions": 3, "skipped": 0}),
    ({"watched": 1, "present": 0, "sessions": 0, "skipped": 0}, {"state": "absent", "sessions": 0, "skipped": 0}),
    ({"watched": 0, "present": 0, "sessions": 0, "skipped": 0}, {"state": "off", "sessions": 0, "skipped": 0}),
    ({"watched": 1, "present": 1, "sessions": "C:\\secret", "skipped": -4}, {"state": "watching", "sessions": None,
                                                                            "skipped": None}),
])
def test_health_serves_the_instance_row_with_a_fixed_word(tmp_path, raw, served):
    body = {"uptime_s": 1, "store": {}, "live": {}, "instances": {KIND: raw, "evil": {"state": "x"}}}
    detail = api.health(view_for(tmp_path / "none.sqlite3", tmp_path), FakeCollector(body), NOW)["collector_detail"]
    assert detail["instances"] == {KIND: served}


def test_health_from_an_older_collector_has_no_instance_row(tmp_path):
    body = {"uptime_s": 1, "store": {}, "live": {}}
    detail = api.health(view_for(tmp_path / "none.sqlite3", tmp_path), FakeCollector(body), NOW)["collector_detail"]
    assert "instances" not in detail


# --- 9. the schema -----------------------------------------------------------------------------------------------------------
def test_the_schema_knows_the_kind_the_source_and_the_type():
    assert KIND in schema.AGENT_KINDS and "claude.usage-ledger" in schema.SOURCE_KINDS
    assert "usage.reported" in schema.EVENT_TYPES and "usage.reported" in schema.NATIVE_KEY
    good = reported_event(1, 1, usd=0.5)
    assert good["data"]["cost_basis"] == "reported" and good["agent"]["kind"] == KIND


@pytest.mark.parametrize("extra, field", [({"model": "anthropic/x"}, "unknown field"), ({"session": "local_x"}, "unknown field"),
                                          ({"cost_basis": "invoice"}, "cost_basis"), ({"input": -1}, "input"),
                                          ({"billing": "free"}, "billing")])
def test_the_reported_event_refuses_anything_but_its_numbers(extra, field):
    data = {"input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "models": 1, "cost_basis": "unknown",
            "billing": "api", **extra}
    with pytest.raises(schema.SchemaError, match=field):
        schema.build_event("usage.reported", agent_kind=KIND, native_key="k", ts=to_ts(NOW), observed_ts=to_ts(NOW),
                           run_id=schema.make_run_id(KIND, "x"), data=data, source_kind="claude.usage-ledger",
                           adapter_version="1.0.0", attribution="record", cursor="h:0123456789abcdef",
                           redaction_version="1")


def test_a_pruned_ledger_run_leaves_nothing_on_the_board_or_in_usage(tmp_path):
    old = [reported_event(i, 60 * 24 * 100 + i, usd=0.1) for i in range(1, 4)]
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append(old)
        assert s.prune(now=NOW).runs == 1
        assert {e["type"] for e in s.iter_events()} == {"run.summary"}
    view = view_for(path, tmp_path)
    assert list(_board_rows(api.live(view, "off", NOW))) == []
    assert list(_board_rows(api.attention(view, "off", NOW))) == []
    windows = api.usage(view, "off", NOW)["windows"]
    assert all(not w["kinds"] and not w["reported"] for w in windows.values())


# --- 10. review round: junctions below .claude, the idle budget, the cap's ranking ------------------------------------------
@pytest.mark.parametrize("where", ["projects", "subagents"])
def test_a_junction_at_projects_or_subagents_is_never_followed(tmp_path, salt, store, monkeypatch, where):
    base = base_of(tmp_path)
    root = f3.session_root(base, SID[0])
    outside = tmp_path / "outside"
    if where == "projects":
        fx.write_jsonl(fx.main_path(outside / "claude", SESS[0]), fx.session_records(SESS[0]))
        made = junction(root / "projects", outside / "claude" / "projects")
    else:
        fx.write_jsonl(fx.main_path(root, SESS[0]), fx.session_records(SESS[0]))
        fx.write_jsonl(outside / "subs" / f"agent-{fx.AGENT}.jsonl", fx.subagent_records(SESS[0]))
        made = junction(root / "projects" / fx.PROJECT / SESS[0] / "subagents", outside / "subs")
    if not made:
        pytest.skip("directory junctions are not available here")
    opened, listed = [], []
    real, real_scandir = _fileio.open_shared_read, os.scandir
    monkeypatch.setattr(_fileio, "open_shared_read", lambda p: opened.append(str(p)) or real(p))
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(os.fsdecode(p).replace("\\", "/")) or real_scandir(p))
    ingest_once(transcript(tmp_path, salt, c3.RootWatch(base)), store, force_flush=True)
    assert not [p for p in opened if "outside" in p]
    mine = str(root).replace("\\", "/")
    assert not [p for p in listed if p.startswith(mine) and p.rstrip("/").endswith("/" + where)]  # never listed
    assert {e["run_id"] for e in events(store)} <= {schema.make_run_id(KIND, SESS[0])}  # the main file only, if any


def test_a_junction_swapped_in_below_the_root_after_listing_is_refused_at_open(tmp_path, salt, store, monkeypatch):
    base = base_of(tmp_path)
    root = f3.write_session(base, SID[0], SESS[0])
    adapter = transcript(tmp_path, salt, c3.RootWatch(base, rescan_s=10 ** 9))
    adapter.discover()
    project = root / "projects" / fx.PROJECT
    project.rename(tmp_path / "moved")
    if not junction(project, tmp_path / "moved"):
        pytest.skip("directory junctions are not available here")
    with pytest.raises(PermissionError):
        adapter._open(f"projects/{fx.PROJECT}/{SESS[0]}.jsonl", project / f"{SESS[0]}.jsonl",
                      ct.Root(root, "3p:x", KIND, c3.RootWatch(base).roots()[0].chain))


def test_an_index_entry_under_a_swapped_junction_is_refused_at_open(tmp_path):
    base = base_of(tmp_path)
    path = f3.write_index(base, 1, SESS[0])
    org = f3.org_dir(base)
    org.rename(tmp_path / "moved-org")
    if not junction(org, tmp_path / "moved-org"):
        pytest.skip("directory junctions are not available here")
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", Salt.fixed())
    root = di.IndexRoot("3p:agent-mode", base, "agent-mode", KIND, instance="enterprise")
    rel = f"local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{path.name}"
    with pytest.raises(PermissionError):
        adapter._open(rel, path, root)
    assert adapter.stats.scope_violations == 1


def test_an_idle_registry_root_is_polled_at_the_rescan_cadence_and_a_live_one_every_poll(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])  # live
    f3.session_root(base, SID[1])  # idle: no registry file
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono), live)
    ingest_once(registry, store)
    idle = registry.children[f"3p:local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{SID[1]}/.claude"]
    busy = registry.children[f"3p:local-agent-mode-sessions/{f3.ACCT}/{f3.ORG}/{SID[0]}/.claude"]
    polls = (idle.stats.polls, busy.stats.polls)
    mono.t += 5
    ingest_once(registry, store)
    assert (idle.stats.polls, busy.stats.polls) == (polls[0], polls[1] + 1)
    a2.write_registry(f3.session_root(base, SID[1]), 4343, SESS[1])  # a session starts in the idle root
    live.alive[4343] = str(a2.FT0 + 4343)
    mono.t += 26
    ingest_once(registry, store)
    assert idle.stats.polls == polls[0] + 1 and schema.make_run_id(KIND, SESS[1]) in registry.live_run_ids


def test_an_idle_transcript_root_is_relisted_when_touched_or_at_its_backstop_and_an_active_one_every_pass(
        tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    root = f3.write_session(base, SID[0], SESS[0])
    _age(fx.main_path(root, SESS[0]).parent)  # written long ago (a recent file makes the first listing a change)
    watch = c3.RootWatch(base, mono=mono)
    adapter = transcript(tmp_path, salt, watch)
    adapter.mono = mono
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.root_listings == 1
    mono.t += 10
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == 1  # the first listing of old files is not a change: idle at once
    count = store.count()
    fx.append_jsonl(fx.main_path(root, SESS[0]), [fx.assistant(90, 90, "msg_a3d_idle", session=SESS[0])])
    mono.t += 10
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == 1 and store.count() == count  # idle: the cached listing (not yet seen)
    key = watch.roots()[0].key
    watch.touch(key)  # its registry child saw activity
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == 2 and store.count() > count  # relisted at once: the new line is read
    mono.t += 1
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == 3  # it just changed: listed on every pass
    mono.t += ct.EXTRA_ACTIVE_S + 1
    ingest_once(adapter, store)  # quiet for 5 minutes: idle from this listing on
    listings = adapter.stats.root_listings
    mono.t += ct.EXTRA_IDLE_S - 1
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == listings
    mono.t += 2
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == listings + 1  # the backstop


def test_the_registry_wrapper_touches_a_root_on_a_full_poll_only(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    _age(path.parent)
    watch = c3.RootWatch(base, mono=mono)
    registry = multi(tmp_path, salt, watch, a2.FakeLiveness({}))
    ingest_once(registry, store)
    key = next(iter(registry.children))
    first = watch.touches(key)
    assert first == 1  # new: polled in full
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)  # the first poll emitted (not settled): read in full once more, then stamped
    settled = watch.touches(key)
    for _ in range(2):
        mono.t += c3.IDLE_POLL_S + 1
        ingest_once(registry, store)
    assert watch.touches(key) == settled  # an unchanged idle root is skipped: no touch
    a2.write_registry(f3.session_root(base, SID[0]), 4343, SESS[1])
    _age(path.parent, 1800)
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    assert watch.touches(key) == settled + 1


def test_the_cap_ranks_roots_by_their_sessions_and_projects_folders_too(tmp_path):
    base = base_of(tmp_path)
    for i, sid in enumerate(SID):
        root = f3.session_root(base, sid)
        (root / "sessions").mkdir()
        os.utime(root / "sessions", ns=(10 ** 18, 10 ** 18))
        os.utime(root, ns=(10 ** 18 + i * 10 ** 9, 10 ** 18 + i * 10 ** 9))
    old = f3.session_root(base, SID[0])
    os.utime(old / "sessions", ns=(2 * 10 ** 18, 2 * 10 ** 18))  # the oldest .claude, with a new session file
    watch = c3.RootWatch(base, max_roots=2)
    assert [r.rel.split("/")[3] for r in watch.roots()] == [SID[0], SID[3]]


@pytest.mark.parametrize("name", ["２０２６-11-17.ndjson", "2026-11-17.ndjson.tmp", "2026-1-17.ndjson"])
def test_a_ledger_name_outside_the_rule_is_never_listed(tmp_path, salt, store, name):
    folder = f3.org_dir(base_of(tmp_path)) / "usage-ledger"
    folder.mkdir(parents=True)
    (folder / name).write_text(json.dumps(f3.ledger_line(NOW_MS)) + "\n", encoding="utf-8")
    adapter = ledger(tmp_path, salt)
    assert adapter.discover() == []


# --- 11. Antigravity worktree conversations fold into their real project by project_id ------------------------------------
import agents_antigravity_fixtures as ag  # noqa: E402

from core.agents.adapters import antigravity as agm  # noqa: E402
from tools import agents_backfill as bf  # noqa: E402

WT_ID = "0123456789abcdef01" "23456789abcdef0123"  # a 36-character worktree id
WT_URI = f"file:///c:/Users/someone/.gemini/antigravity/worktrees/{WT_ID}/CANARYwtname"
REAL = {"x": "file:///c:/work/Real%20Project", "y": "file:///d:/other/Second"}


def ag_rows(spec):
    """[(n, workspace uri, project_id)] -> summary rows (conversation ids ag.conv_id(n))."""
    return [ag.summary_row(ag.conv_id(n)) | {"workspace_uris": uri, "project_id": pid} for n, uri, pid in spec]


def ag_projects(tmp_path, salt, spec, store=None):
    root = tmp_path / "ag"
    ag.write_db(root, ag_rows(spec))
    own = store is None
    store = store or Store(":memory:", salt)
    try:
        adapter = agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW)
        ingest_once(adapter, store)
        labels = {e["run_id"]: e["data"].get("project_label") for e in store.iter_events() if e["type"] == "run.started"}
        return {n: labels.get(agm.run_id_of(ag.conv_id(n))) for n, _, _ in spec}, adapter
    finally:
        if own:
            store.close()


def real_hash(salt, uri):
    return salt.hash(projects.project_key(projects.workspace_path(uri)))


def test_a_worktree_conversation_takes_the_one_real_project_of_its_project_id(tmp_path, salt):
    got, adapter = ag_projects(tmp_path, salt, [(1, REAL["x"], "pid-1"), (2, WT_URI, "pid-1"), (3, REAL["y"], "pid-2")])
    assert got == {1: real_hash(salt, REAL["x"]), 2: real_hash(salt, REAL["x"]), 3: real_hash(salt, REAL["y"])}
    assert adapter.stats.ag_worktree_folded == 1 and adapter.stats.ag_worktree_unmapped == 0


def test_an_ambiguous_project_id_gives_no_project(tmp_path, salt):
    got, adapter = ag_projects(tmp_path, salt, [(1, REAL["x"], "pid-1"), (2, REAL["y"], "pid-1"), (3, WT_URI, "pid-1")])
    assert got[3] is None and adapter.stats.ag_worktree_unmapped == 1


@pytest.mark.parametrize("pid", ["pid-9", None, ""])
def test_a_worktree_whose_project_id_maps_nowhere_gives_no_project(tmp_path, salt, pid):
    got, _ = ag_projects(tmp_path, salt, [(1, REAL["x"], "pid-1"), (2, WT_URI, pid), (3, WT_URI, "pid-1x")])
    assert got[2] is None and got[3] is None  # never the worktree's own hash
    assert real_hash(salt, WT_URI) not in got.values()


def test_two_worktrees_never_map_to_each_other(tmp_path, salt):
    got, _ = ag_projects(tmp_path, salt, [(1, WT_URI, "pid-1"), (2, WT_URI.replace("CANARY", "Other"), "pid-1")])
    assert got == {1: None, 2: None}


def test_project_id_values_and_worktree_names_are_never_stored(tmp_path, salt, caplog):
    caplog.set_level("DEBUG")
    planted = r"C:\Users\someone\CANARYpid\secret"
    with Store(tmp_path / "e.sqlite3", salt) as s:
        ag_projects(tmp_path, salt, [(1, REAL["x"], planted), (2, WT_URI, planted)], store=s)
        dump = "\n".join(body for (body,) in s._conn.execute("SELECT body FROM events"))
    for marker in ("CANARYpid", "CANARYwtname", WT_ID, "worktrees"):
        assert marker not in dump and marker not in caplog.text


@pytest.mark.parametrize("path, hit", [
    (r"C:\Users\someone\.gemini\antigravity\worktrees\abc\name", True),
    ("c:/users/someone/.GEMINI/Antigravity/Worktrees/abc", True),
    (r"C:\Users\someone\.gemini\antigravity\worktrees", False),  # the folder itself: no worktree in it
    (r"C:\work\.gemini\antigravity\brain\abc", False),
    (r"C:\work\project\.claude\worktrees\abc", False),  # a Claude side session: A3b's fold, not this one
    (None, False)])
def test_ag_worktree(path, hit):
    assert agm.ag_worktree(path) is hit


def test_a_subagent_file_in_a_worktree_gives_no_project(tmp_path, salt):
    base = agm._Base(tmp_path, salt)
    assert base._project([WT_URI]) is None and base.stats.ag_worktree == 1
    assert base._project([REAL["x"]]) == real_hash(salt, REAL["x"])


def test_refold_rewrites_stored_worktree_projects_and_removes_ambiguous_ones(tmp_path, salt):
    spec = [(1, REAL["x"], "pid-1"), (2, WT_URI, "pid-1"), (3, REAL["x"], "pid-2"), (4, REAL["y"], "pid-2"),
            (5, WT_URI, "pid-2"), (6, REAL["y"], "pid-3")]
    path = tmp_path / "events.sqlite3"
    with Store(path, salt) as store:
        ag_projects(tmp_path, salt, spec, store=store)
        old = real_hash(salt, WT_URI)  # what the adapter stored before A3d: the worktree's own hash
        for n in (2, 5):
            store._conn.execute("UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE run_id = ? "
                                "AND type = 'run.started'", (old, agm.run_id_of(ag.conv_id(n))))
        gen = store.rewrite_gen()
        copy = tmp_path / "copies"
        copy.mkdir()
        dry = bf.refold_antigravity(store, tmp_path / "ag", salt, copy, dry_run=True)
        assert dry["ag_worktree_runs"] == 2 and dry["ag_to_refold"] == 2 and store.rewrite_gen() == gen
        counts = bf.refold_antigravity(store, tmp_path / "ag", salt, copy, dry_run=False)
        assert counts["ag_refolded"] == 1 and counts["ag_removed"] == 1 and store.rewrite_gen() == gen + 1
        labels = {e["run_id"]: e["data"].get("project_label") for e in store.iter_events() if e["type"] == "run.started"}
        assert labels[agm.run_id_of(ag.conv_id(2))] == real_hash(salt, REAL["x"])
        assert labels[agm.run_id_of(ag.conv_id(5))] is None  # pid-2 names two real projects
        assert labels[agm.run_id_of(ag.conv_id(6))] == real_hash(salt, REAL["y"])  # not a worktree: untouched
        again = bf.refold_antigravity(store, tmp_path / "ag", salt, copy, dry_run=False)
        assert again["ag_to_refold"] == 0 and store.rewrite_gen() == gen + 1


def test_refold_without_an_antigravity_folder_does_nothing(tmp_path, salt):
    with Store(tmp_path / "events.sqlite3", salt) as store:
        copy = tmp_path / "copies"
        copy.mkdir()
        assert bf.refold_antigravity(store, tmp_path / "none", salt, copy, dry_run=False)["ag_rows"] == 0


# --- 12. mutation round: tests that tell each of two guards apart ----------------------------------------------------------
def test_non_hex_account_and_session_folders_are_never_looked_at(tmp_path):
    base = base_of(tmp_path)
    f3.write_session(base, SID[0], SESS[0])
    outside = tmp_path / "outside"
    (outside / ".claude").mkdir(parents=True)
    modes = base / "local-agent-mode-sessions"
    if not junction(modes / "not-hex-acct", outside) or not junction(f3.org_dir(base) / "NOTHEX12", outside):
        pytest.skip("directory junctions are not available here")
    watch = c3.RootWatch(base)
    assert len(watch.roots()) == 1
    assert watch.stats.links_refused == 0  # skipped by name: not even lstat'ed


@pytest.mark.parametrize("rel", [
    "local-agent-mode-sessions/0123abcd/0123abcd/0123abc/.claude",
    "local-agent-mode-sessions/0123abcd/0123abcd/0123abcd/x/.claude",
    "local-agent-mode-sessions/" "0123abcd/0123abcd/0123ABCG/.claude",
    "local-agent-mode-sessions/0123abcd/0123abcd/../.claude",
    "local-agent-mode-sessions/0123abcd/0123abcd/0123abcd/.claude/projects"])
def test_the_session_root_rule_refuses_anything_else(rel):
    assert not c3.SESSION_ROOT_RX.fullmatch(rel)
    assert c3.SESSION_ROOT_RX.fullmatch("local-agent-mode-sessions/0123abcd/0123abcd/0123abcd/.claude")


MODEL_OK = {"inputTokens": 1, "outputTokens": 1, "cacheReadTokens": 0, "cacheWriteTokens": 0}


def test_a_model_without_an_output_count_skips_the_line():
    stats = c3.LedgerStats()
    rec = {"v": 1, "ts": NOW_MS, "models": {"a/x": {"inputTokens": 1, "cacheReadTokens": 0, "cacheWriteTokens": 0}}}
    assert c3.parse_line(rec, stats) is None and stats.bad_numbers == 1


@pytest.mark.parametrize("value, error", [(True, True), (False, False), ("yes", None), (1, None), (None, None)])
def test_is_error_is_kept_only_as_a_real_bool(value, error):
    rec = {"v": 1, "ts": NOW_MS, "isError": value, "models": {"a/x": dict(MODEL_OK)}}
    data = c3.parse_line(rec, c3.LedgerStats())[1]
    assert data.get("error") is error


def test_a_grown_ledger_is_read_from_where_the_last_read_ended(tmp_path, salt, store):
    path = f3.write_ledger(base_of(tmp_path), "2026-11-17", [f3.ledger_line(NOW_MS - 3000), f3.ledger_line(NOW_MS - 2000)])
    adapter = ledger(tmp_path, salt)
    ingest_once(adapter, store)
    with path.open("ab") as handle:
        handle.write((json.dumps(f3.ledger_line(NOW_MS - 1000)) + "\n").encode())
    ingest_once(adapter, store)
    assert adapter.stats.lines == 3 and len(events(store, "usage.reported")) == 3


def test_a_large_ledger_is_never_opened(tmp_path, salt, store, monkeypatch):
    f3.write_ledger(base_of(tmp_path), "2026-11-16", [f3.ledger_line(NOW_MS - 3000)] * 50)
    opened = []
    real = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda p: opened.append(p) or real(p))
    adapter = ledger(tmp_path, salt, max_bytes=100)
    ingest_once(adapter, store)
    assert opened == [] and adapter.stats.skipped_large == 1


def test_a_junction_swapped_in_above_a_ledger_after_listing_is_refused_at_the_read(tmp_path, salt):
    base = base_of(tmp_path)
    path = f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000)])
    adapter = c3.UsageLedgerAdapter(c3.RootWatch(base), salt, clock=lambda: NOW)
    org = f3.org_dir(base)
    org.rename(tmp_path / "moved")  # after the listing, before the read: the read's own chain check must catch it
    if not junction(org, tmp_path / "moved"):
        pytest.skip("directory junctions are not available here")
    rel = path.relative_to(base).as_posix()
    chain = (base, base / "local-agent-mode-sessions", org.parent, org, org / "usage-ledger")
    assert adapter._read(rel, path, chain, lambda _cid: None) == (None, None)
    assert adapter.stats.scope_violations == 1 and adapter.stats.files_read == 0


def test_a_new_line_in_one_of_two_roots_with_the_same_session_is_read(tmp_path, salt, store):
    base = base_of(tmp_path)
    first = f3.write_session(base, SID[0], SESS[0])
    f3.write_session(base, SID[1], SESS[0])  # the same rel under a second root
    adapter = transcript(tmp_path, salt, c3.RootWatch(base))
    ingest_once(adapter, store, force_flush=True)
    ingest_once(adapter, store)  # settled: both files skipped by their listing stamps
    count = store.count()
    fx.append_jsonl(fx.main_path(first, SESS[0]), [fx.assistant(90, 90, "msg_a3d_first_only", session=SESS[0])])
    adapter.mono = lambda: 10 ** 9  # past the idle relisting time
    ingest_once(adapter, store)
    assert store.count() > count


def test_a_cost_without_the_reported_basis_is_never_served(tmp_path):
    event = reported_event(1, 10)
    event["data"]["cost_usd"] = 9.0  # basis "unknown": not a figure the ledger vouches for
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append([event])
    cost = api.usage(view_for(path, tmp_path), "off", NOW)["windows"]["today"]["reported"][KIND]["cost"]
    assert cost["usd"] is None and cost["priced_requests"] == 0


def test_old_reported_usage_is_trimmed_from_memory(tmp_path):
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append([reported_event(1, 10), reported_event(2, 60 * 24 * (api.USAGE_KEEP_DAYS + 2))])
    view = view_for(path, tmp_path)
    api.usage(view, "off", NOW)
    assert len(view.state().reported) == 1


@pytest.mark.parametrize("pid", [None, ""])
def test_an_empty_project_id_never_maps(tmp_path, salt, pid):
    got, _ = ag_projects(tmp_path, salt, [(1, REAL["x"], pid), (2, WT_URI, pid)])
    assert got[2] is None


def test_the_refold_command_folds_antigravity_runs_too(tmp_path, capsys):
    folder = tmp_path / "localappdata" / "MissionControl" / "agents"
    collector.ensure_private_dir(folder)
    salt = Salt.load_or_create(folder)
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        ag_projects(tmp_path, salt, [(1, REAL["x"], "pid-1"), (2, WT_URI, "pid-1")], store=store)
        store._conn.execute("UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE run_id = ? "
                            "AND type = 'run.started'", (real_hash(salt, WT_URI), agm.run_id_of(ag.conv_id(2))))
    args = ["--refold", "--store", str(path), "--claude-dir", str(tmp_path / "no-claude"),
            "--antigravity-dir", str(tmp_path / "ag")]
    assert bf.main([*args, "--dry-run"]) == 0
    assert "ag_to_refold=1" in capsys.readouterr().out
    assert bf.main(args) == 0
    out = capsys.readouterr().out
    assert "ag_refolded=1" in out and "CANARY" not in out and WT_ID not in out
    with Store(path, salt) as store:
        labels = {e["run_id"]: e["data"].get("project_label") for e in store.iter_events() if e["type"] == "run.started"}
    assert labels[agm.run_id_of(ag.conv_id(2))] == real_hash(salt, REAL["x"])


@pytest.mark.parametrize("where", ["org", "usage-ledger"])
def test_a_junctioned_ledger_folder_is_never_listed(tmp_path, salt, where):
    base = base_of(tmp_path)
    path = f3.write_ledger(base, "2026-11-17", [f3.ledger_line(NOW_MS - 3000)])
    watch = c3.RootWatch(base, rescan_s=10 ** 9)
    adapter = c3.UsageLedgerAdapter(watch, salt, clock=lambda: NOW)
    assert len(watch.orgs()) == 1  # listed before the swap: the discovery's own checks must catch it
    folder = path.parent if where == "usage-ledger" else f3.org_dir(base)
    folder.rename(tmp_path / "moved")
    if not junction(folder, tmp_path / "moved"):
        pytest.skip("directory junctions are not available here")
    assert adapter.discover() == []


# --- 13. the measured idle budget at 256 roots: no re-read of what did not change ----------------------------------------
def _age(folder: Path, seconds: float = 3600) -> None:
    old = time.time() - seconds
    for f in folder.iterdir():
        os.utime(f, (old, old))


def test_an_idle_child_with_an_unchanged_listing_is_not_read_again(tmp_path, salt, store, monkeypatch):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])  # its process is not running
    _age(path.parent)
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono), a2.FakeLiveness({}))
    ingest_once(registry, store)
    child = next(iter(registry.children.values()))
    opened = []
    real = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda p: opened.append(str(p)) or real(p))
    for _ in range(3):
        mono.t += c3.IDLE_POLL_S + 1
        ingest_once(registry, store)
    assert opened == [] and registry.stats.as_counts()["roots.idle_skipped"] >= 2
    polls = child.stats.polls
    a2.write_registry(f3.session_root(base, SID[0]), 4343, SESS[1])  # a new session file: the listing changed
    _age(path.parent, 1800)
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    assert child.stats.polls == polls + 1 and any(p.endswith("4343.json") for p in opened)


def test_a_racy_mtime_or_a_wipe_polls_the_idle_child_in_full(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    _age(path.parent)
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono), a2.FakeLiveness({}))
    ingest_once(registry, store)
    child = next(iter(registry.children.values()))
    registry.wall = lambda: path.stat().st_mtime + 1  # the file looks just written: its stamp is not trusted
    mono.t += c3.IDLE_POLL_S + 1
    polls = child.stats.polls
    ingest_once(registry, store)
    assert child.stats.polls == polls + 1
    registry.wall = time.time
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)  # stamped again
    registry.forget_emitted()  # a wipe: every child is read in full again
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    assert child.stats.polls == polls + 3


def test_the_index_builds_events_only_for_entries_that_changed(tmp_path, salt, store):
    base = base_of(tmp_path)
    for i in range(5):
        f3.write_index(base, 1 + i, SESS[i])
    adapter = index_adapter(tmp_path, salt, c3.RootWatch(base))
    adapter.mono = mono = Mono()
    ingest_once(adapter, store)
    built = adapter.stats.events["run.info"]
    assert built == 5
    ingest_once(adapter, store)
    assert adapter.stats.events["run.info"] == built  # nothing changed: nothing built
    entry = f3.write_index(base, 1, SESS[0], archived=True)
    old = time.time() - 120
    os.utime(entry, (old, old))
    mono.t += di.EXTRA_EVERY_S + 1  # the extra roots' next load
    ingest_once(adapter, store)
    assert adapter.stats.events["run.info"] == built + 1 and len(events(store, "run.info")) == 6


def test_the_extra_index_roots_are_loaded_every_30_s_and_at_once_after_a_wipe(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    f3.write_index(base, 1, SESS[0])
    adapter = index_adapter(tmp_path, salt, c3.RootWatch(base))
    adapter.mono = mono
    ingest_once(adapter, store)
    assert len(events(store, "run.info")) == 1
    f3.write_index(base, 2, SESS[1])
    mono.t += di.EXTRA_EVERY_S - 1
    ingest_once(adapter, store)
    assert len(events(store, "run.info")) == 1  # not yet: the extra roots' last load is reused
    mono.t += 2
    ingest_once(adapter, store)
    assert len(events(store, "run.info")) == 2
    f3.write_index(base, 3, SESS[2])
    adapter.forget_emitted()  # a wipe: loaded again at the next poll
    ingest_once(adapter, store)
    assert len(events(store, "run.info")) == 3
    f3.write_index(base, 4, SESS[3])
    adapter.titles_purged()  # cached entries may hold titles: loaded again
    ingest_once(adapter, store)
    assert schema.make_run_id(KIND, SESS[3]) in {e["run_id"] for e in events(store, "run.info")}


@pytest.mark.parametrize("where", ["org", "sessions"])
def test_a_junction_swapped_in_above_an_idle_root_is_never_listed_by_the_stamp(tmp_path, salt, store, monkeypatch, where):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    _age(path.parent)
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono, rescan_s=10 ** 9), a2.FakeLiveness({}))
    ingest_once(registry, store)  # polled in full and stamped
    child = next(iter(registry.children.values()))
    swapped = f3.org_dir(base) if where == "org" else path.parent
    swapped.rename(tmp_path / "moved")  # the same files behind the junction: the same listing stamp
    if not junction(swapped, tmp_path / "moved"):
        pytest.skip("directory junctions are not available here")
    listed = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(os.fsdecode(p)) or real(p))
    polls = child.stats.polls
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    assert not [p for p in listed if "sessions" in p]  # nothing below the junction is listed
    assert child.stats.polls == polls + 1  # polled in full: its own checks refuse it
    assert child.stats.source_absent + child.stats.scope_violations >= 1


def test_a_titles_switch_reloads_the_extra_index_entries_at_once(tmp_path, salt, store):
    base = base_of(tmp_path)
    f3.write_index(base, 1, SESS[0], title="A plain title")
    adapter = index_adapter(tmp_path, salt, c3.RootWatch(base))
    flag = [False]
    adapter.titles = lambda: flag[0]
    adapter.mono = Mono()
    ingest_once(adapter, store)
    assert all(e["data"].get("title") is None for e in events(store, "run.info"))
    flag[0] = True  # the user turns titles on: the cached entries were parsed under the other rule
    ingest_once(adapter, store)
    assert any(e["data"].get("title") is not None for e in events(store, "run.info"))


def test_the_main_index_keeps_its_60_s_forced_reread(tmp_path, salt, store):
    mono = Mono()
    a2.write_desktop(tmp_path / "cdata", 1, SESS[0])
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: time.time() + 10,
                                           mono=mono)
    ingest_once(adapter, store)
    read = adapter.stats.files_read
    mono.t += di.REREAD_S + 1
    ingest_once(adapter, store)
    assert adapter.stats.files_read == read + 1  # an unchanged main-index file is still read once a minute



def test_a_restart_mid_turn_lists_a_recently_written_root_on_every_pass(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    f3.write_session(base, SID[0], SESS[0])  # written just now: the session is in the middle of a turn
    adapter = transcript(tmp_path, salt, c3.RootWatch(base, mono=mono))
    adapter.mono = mono
    ingest_once(adapter, store, force_flush=True)
    mono.t += 10
    ingest_once(adapter, store)
    assert adapter.stats.root_listings == 2  # active from the first listing: not left to the 300 s backstop


def test_a_recent_status_write_touches_a_skipped_idle_root(tmp_path, salt, store):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    _age(path.parent, 60)  # older than RACY_S, newer than RECENT_S: written a minute ago
    watch = c3.RootWatch(base, mono=mono)
    registry = multi(tmp_path, salt, watch, a2.FakeLiveness({}))
    key = None
    for _ in range(3):
        ingest_once(registry, store)
        key = key or next(iter(registry.children))
        mono.t += c3.IDLE_POLL_S + 1
    before = watch.touches(key)
    skipped = registry.stats.as_counts()["roots.idle_skipped"]
    ingest_once(registry, store)
    assert registry.stats.as_counts()["roots.idle_skipped"] == skipped + 1  # skipped (nothing to read again) ...
    assert watch.touches(key) == before + 1  # ... yet its transcripts are listed: a VM-pid session may be busy


def test_a_poll_that_ended_a_run_or_failed_is_not_stamped(tmp_path, salt, store, monkeypatch):
    base, mono = base_of(tmp_path), Mono()
    path = a2.write_registry(f3.session_root(base, SID[0]), 4242, SESS[0])
    _age(path.parent)
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    registry = multi(tmp_path, salt, c3.RootWatch(base, mono=mono), live)
    ingest_once(registry, store)
    child = next(iter(registry.children.values()))
    assert child.live_run_ids
    live.alive.clear()  # a liveness blip (access denied reads as gone): the run is ended ...
    ingest_once(registry, store)
    assert not child.live_run_ids
    live.alive[4242] = str(a2.FT0 + 4242)  # ... and the process is still there
    polls = child.stats.polls
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)  # not stamped by the poll that ended it: read in full, the S2 rule reopens the run
    assert child.stats.polls == polls + 1 and child.live_run_ids
    live.alive.clear()
    for _ in range(3):  # ended again, then settled and stamped
        mono.t += c3.IDLE_POLL_S + 1
        ingest_once(registry, store)
    a2.write_registry(f3.session_root(base, SID[0]), 4343, SESS[1])  # the listing changes: a full poll is due ...
    _age(path.parent, 1800)
    real = child.poll

    def failing(get_cursor, *, force_flush=False):  # ... and it fails inside the adapter (caught and counted there)
        child.stats.errors["Boom"] += 1
        return iter(())
    monkeypatch.setattr(child, "poll", failing)
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    monkeypatch.setattr(child, "poll", real)
    polls = child.stats.polls
    mono.t += c3.IDLE_POLL_S + 1
    ingest_once(registry, store)
    assert child.stats.polls == polls + 1  # the failed poll left no stamp: read in full again


def test_index_reemits_survive_a_failed_build(tmp_path, salt, store, monkeypatch):
    base = base_of(tmp_path)
    f3.write_index(base, 1, SESS[0])
    adapter = index_adapter(tmp_path, salt, c3.RootWatch(base))
    ingest_once(adapter, store)
    adapter.titles_purged()
    real = adapter._event
    monkeypatch.setattr(adapter, "_event", lambda *a: (_ for _ in ()).throw(ValueError("boom")))
    ingest_once(adapter, store)  # the build fails: counted, nothing stored
    assert adapter._reemit_all is True  # kept for the next poll
    monkeypatch.setattr(adapter, "_event", real)
    built = adapter.stats.events["run.info"]
    ingest_once(adapter, store)
    assert adapter._reemit_all is False and adapter.stats.events["run.info"] == built + 1  # re-emitted now


def test_the_refold_ignores_rows_the_live_poll_ignores(tmp_path, salt):
    rows = ag_rows([(1, REAL["x"], "pid-1"), (2, WT_URI, "pid-1")])
    rows.append(ag.summary_row("not a conversation id") | {"workspace_uris": REAL["y"], "project_id": "pid-1"})
    root = tmp_path / "ag"
    ag.write_db(root, rows)
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW), store)
        live = {e["run_id"]: e["data"].get("project_label") for e in store.iter_events() if e["type"] == "run.started"}
        assert live[agm.run_id_of(ag.conv_id(2))] == real_hash(salt, REAL["x"])  # the bad row never counted live
        copy = tmp_path / "copies"
        copy.mkdir()
        counts = bf.refold_antigravity(store, root, salt, copy, dry_run=True)
        assert counts["ag_rows"] == 2 and counts["ag_to_refold"] == 0  # the same fold: nothing to change
