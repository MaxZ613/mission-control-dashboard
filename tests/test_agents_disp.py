"""Stage 4 display fix round (B7 hand check, 2026-11-19): a launched run's project, and a launched process's registry entry.

Bug 1 (the same `#cb7804` on two launches) was the PROJECT name, not a run id: the run detail never showed a run id,
and every launch of one repo folded into the repo's project. Its fix is in the frontend (the detail names the run id).
Bug 2 (a resumed run and a stray "Running now" row with "No project"):
  * a launched run's project is its launch repo's project (run.launched carries the salted hash of the repo folder's
    project key), whatever its transcript said or did not say; a subagent of it inherits it;
  * the registry entry of a process the launcher started is that launch's session (matched by pid AND creation time),
    so a resumed `claude -p` whose registry file names another session id is not a second, project-less run.
No test starts a claude or touches a real store: the launcher's fakes are tests/test_agents_b7.py's.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import agents_a2_fixtures as a2
import pytest

from core.agents import api, collector, projects, schema
from core.agents.adapters import claude_registry as reg
from core.agents.ingest import ingest_once
from core.agents.store import Store, to_ts
from tests.test_agents_b7 import NOW, SALT, H, _temp_home, by_type, result  # noqa: F401
from tools import demo_agents as da

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall


def repo_project(h: H) -> str:
    return SALT.hash(projects.project_key(str(h.work)))


def launch_and_resume(h: H):
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    status, prepared = h.prepare(resume_from=first["launch_id"])
    assert status == 200
    h.commit(prepared)
    return r1, h.record(prepared["launch_id"])


# --- run.launched names the launch repo's project ----------------------------------------------------------------------------
def test_run_launched_carries_the_launch_repos_project_for_a_launch_and_its_resume(tmp_path):
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    launched = {e["run_id"]: e["data"] for e in by_type(h.events, "run.launched")}
    assert launched[r1.run_id]["project"] == repo_project(h) == launched[r2.run_id]["project"]
    # the worktree is NOT the project (it sits under %LOCALAPPDATA%, outside the repo)
    assert SALT.hash(projects.project_key(r1.worktree)) != repo_project(h)
    schema.validate_event(by_type(h.events, "run.launched")[1])


def test_run_launched_has_no_project_when_the_repo_path_names_none(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    record.repo_path = "relative\\folder"  # (a value project_key refuses: no project rather than a wrong one)
    event = h.launcher._launched_event(record)
    assert "project" not in event["data"]


# --- the API: a launched run (and its resume, and their subagents) shows the launch's project -----------------------------------
def store_view(tmp_path, events):
    path = tmp_path / "v.sqlite3"
    with Store(path, SALT) as store:
        store.append(events)
    return api.AgentsView(path, clock=lambda: NOW)


def test_a_resumed_run_without_a_project_of_its_own_shows_its_launchs_project(tmp_path):
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    worktree_project = SALT.hash(projects.project_key(r1.worktree))
    ts = to_ts(NOW)
    sub = da.run_id("claude-code", 91)
    events = [da.started(r1.run_id, ts, project=worktree_project),  # the first run's transcript: the worktree folder
              da.started(r2.run_id, ts),  # the fork's transcript named no cwd (the hand check's "No project")
              da.started(sub, ts, project=worktree_project, parent=r2.run_id, link="subagent")] + h.events
    view = store_view(tmp_path, events)
    want = "#" + repo_project(h)[2:8]
    for run_id in (r1.run_id, r2.run_id, sub):
        run = api.run_detail(view, run_id, "off", now=NOW)["run"]
        assert run["project"] == want and run["project_hash"] == repo_project(h), run_id
    # the same name everywhere a run is named (the board's rows read the same rule)
    rows = {r["run_id"]: r for r in _all_rows(api.live(view, "off", now=NOW))}
    assert rows[r2.run_id]["project"] == want
    # and the projects list counts the launched runs under the repo's project, not the worktree's
    listed = {p["project_hash"]: p["runs"] for p in api.projects(view, "off", now=NOW)["projects"]}
    assert listed.get(repo_project(h)) == 3 and worktree_project not in listed
    # privacy: names are masked at semi as for any other run
    assert api.run_detail(view, r2.run_id, "semi", now=NOW)["run"]["project"] is None


def test_a_launch_without_a_project_leaves_the_transcripts_project(tmp_path):
    """A run.launched stored before this fix carries no project: the run keeps what its transcript said."""
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    old = [dict(e, data={k: v for k, v in e["data"].items() if k != "project"}) for e in h.events]
    own = SALT.hash("C:\\elsewhere")
    view = store_view(tmp_path, [da.started(record.run_id, to_ts(NOW), project=own)] + old)
    assert api.run_detail(view, record.run_id, "off", now=NOW)["run"]["project_hash"] == own


def test_a_planted_launch_project_that_is_no_salted_hash_is_never_a_name(tmp_path):
    """The schema's hash fields also take a user label ("l:..."); a launch's project is only ever a salted hash."""
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    planted = [dict(e, data={**e["data"], "project": "l:Planted"}) if e["type"] == "run.launched" else e
               for e in h.events]
    own = SALT.hash("C:\\elsewhere")
    view = store_view(tmp_path, [da.started(record.run_id, to_ts(NOW), project=own)] + planted)
    run = api.run_detail(view, record.run_id, "off", now=NOW)["run"]
    assert run["project_hash"] == own and run["project"] != "Planted"


def test_an_unowned_run_is_untouched_by_launches(tmp_path):
    h = H(tmp_path)
    h.launch()
    other = da.run_id("claude-code", 92)
    own = SALT.hash("C:\\mine")
    view = store_view(tmp_path, [da.started(other, to_ts(NOW), project=own)] + h.events)
    assert api.run_detail(view, other, "off", now=NOW + timedelta(seconds=1))["run"]["project_hash"] == own


def _all_rows(answer):
    out = []

    def walk(nodes):
        for node in nodes:
            out.append(node)
            walk(node.get("children") or [])
    for group in answer.get("groups") or []:
        walk(group.get("runs") or [])
    walk(answer.get("runs") or [])
    walk(answer.get("older") or [])
    return out


# --- the transcript adapter: a session first seen on a record without a cwd still gets its project (review R3) ---------------
def test_a_session_noted_first_without_a_cwd_takes_the_first_cwd_that_arrives(tmp_path):
    import agents_fixtures as fx
    from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
    root = tmp_path / "claude"
    first = fx.api_request(1, 1)
    first.pop("cwd")  # a forked transcript's first record, say: no cwd on it
    later = fx.user_prompt(2, 2)
    fx.write_jsonl(fx.main_path(root, fx.SESSION), [first, later, fx.assistant(3, 3, "msg_1", stop="end_turn")])
    with Store(":memory:", SALT) as store:
        ingest_once(ClaudeTranscriptAdapter(root, SALT, clock=lambda: NOW), store)
        started = [e for e in store.iter_events() if e["type"] == "run.started"]
    assert started and all(e["data"].get("project_label") == SALT.hash(projects.project_key("C:\\synthetic\\project"))
                           for e in started)


# --- the registry entry of a launched resume is the launch's session --------------------------------------------------------
S_LAUNCH = "6f1e2d3c-4b5a-4987-8a6b-5c4d3e2f1a0b"  # the session the launcher chose (--session-id)
S_OTHER = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"  # the session the resume continues (--resume): what its file may name
S_Z = "22222222-3333-4444-8555-666666666666"  # any other id a file names: what the CLI really runs under
S_USER = "11111111-2222-4333-8444-555555555555"  # the user's own session in another process


def registry(tmp_path, alive, owned):
    ad = reg.ClaudeRegistryAdapter(tmp_path / "claude", SALT, clock=lambda: NOW, liveness=a2.FakeLiveness(alive))
    ad.owned_session = owned
    return ad


def owner(pid=501, created=a2.FT0 + 501, calls=None):
    """The launcher's answer as data: the resume (pid, created) forked S_OTHER into S_LAUNCH."""
    def owned(p, c, named):
        if calls is not None:
            calls.append((p, c, named))
        return S_LAUNCH if (p, c) == (pid, created) and named == S_OTHER else None
    return owned


def runs_of(ad):
    with Store(":memory:", SALT) as store:
        ingest_once(ad, store)
        return {e["run_id"] for e in store.iter_events()}


def rid(session):
    return schema.make_run_id("claude-code", session)


def test_the_registry_entry_of_a_resume_naming_the_resumed_session_lands_on_the_launchs_run(tmp_path):
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle", kind="headless")
    a2.write_registry(tmp_path / "claude", 502, S_USER, status="busy")
    calls = []
    ad = registry(tmp_path, {501: str(a2.FT0 + 501), 502: str(a2.FT0 + 502)}, owner(calls=calls))
    runs = runs_of(ad)
    assert rid(S_LAUNCH) in runs and rid(S_USER) in runs and rid(S_OTHER) not in runs  # the earlier run is not reopened
    assert ad.live_run_ids == frozenset({rid(S_LAUNCH), rid(S_USER)})
    assert ad.stats.launch_sessions == 1 and (501, a2.FT0 + 501, S_OTHER) in calls
    ad._read_cache.clear()
    runs_of(ad)  # (second review L3) the same process on a later poll is not counted again
    assert ad.stats.launch_sessions == 1


def test_a_resumes_entry_naming_any_other_session_is_left_alone(tmp_path):
    """Second review M1: a file naming Z is what the CLI really runs under (its transcript says Z too): one run, Z."""
    a2.write_registry(tmp_path / "claude", 501, S_Z, status="idle", kind="headless")
    ad = registry(tmp_path, {501: str(a2.FT0 + 501)}, owner())
    assert runs_of(ad) == {rid(S_Z)} and ad.stats.launch_sessions == 0


def test_a_registry_entry_is_never_aliased_without_an_exact_creation_time(tmp_path):
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle")
    ad = registry(tmp_path, {501: str(a2.FT0 + 501)}, owner(created=a2.FT0 + 999))
    assert runs_of(ad) == {rid(S_OTHER)} and ad.stats.launch_sessions == 0


def test_a_registry_entry_without_a_proc_start_is_not_asked_about(tmp_path):
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle", procStart=None)
    calls = []
    ad = registry(tmp_path, {}, owner(calls=calls))
    runs_of(ad)
    assert calls == [] and ad.stats.launch_sessions == 0


def test_an_owned_session_answer_that_is_not_a_uuid_or_raises_is_ignored(tmp_path):
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle")
    for owned in (lambda pid, created, named: "not-a-uuid", lambda pid, created, named: 1 / 0):
        ad = registry(tmp_path, {501: str(a2.FT0 + 501)}, owned)
        assert runs_of(ad) == {rid(S_OTHER)}


def test_the_registry_without_an_owner_lookup_is_as_before(tmp_path):
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle")
    ad = reg.ClaudeRegistryAdapter(tmp_path / "claude", SALT, clock=lambda: NOW,
                                   liveness=a2.FakeLiveness({501: str(a2.FT0 + 501)}))
    assert runs_of(ad) == {rid(S_OTHER)}


def test_a_registry_file_left_behind_by_an_ended_resume_never_reopens_the_earlier_run(tmp_path):
    """(review R1) Stop terminates the job: the CLI's registry file can stay. The resumed session never reopens."""
    a2.write_registry(tmp_path / "claude", 501, S_OTHER, status="idle", kind="headless")
    ad = registry(tmp_path, {501: str(a2.FT0 + 501)}, owner())
    with Store(":memory:", SALT) as store:
        ingest_once(ad, store)
        ad.liveness.alive.clear()  # the process is gone, its file is not
        ingest_once(ad, store)
        events = list(store.iter_events())
    assert rid(S_OTHER) not in {e["run_id"] for e in events}
    ends = [e["data"].get("exit_reason") for e in events if e["run_id"] == rid(S_LAUNCH) and e["type"] == "run.ended"]
    assert ends == ["process_dead"]


# --- the launcher answers which session a resume of its own is ---------------------------------------------------------------
def test_the_launcher_names_the_session_of_a_resume_it_started_only_for_the_resumed_id(tmp_path):
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    assert r2.resume_session == r1.session_id
    assert h.launcher.session_of_process(r2.pid, r2.created, r1.session_id) == r2.session_id
    assert h.launcher.session_of_process(r2.pid, r2.created, S_Z) is None  # M1: another id is left alone
    assert h.launcher.session_of_process(r2.pid, r2.created, r2.session_id) is None  # (already the right one)
    assert h.launcher.session_of_process(r2.pid, r2.created + 1, r1.session_id) is None  # a reused pid
    assert h.launcher.session_of_process(r1.pid, r1.created, r1.session_id) is None  # not a resume
    assert h.launcher.session_of_process(None, None, None) is None
    h.jobs.finish(r2.pid, result(r2.session_id))
    h.launcher.tick()
    # (review R1) an ended resume's process keeps its answer: a stopped CLI can leave its registry file behind
    assert h.launcher.session_of_process(r2.pid, r2.created, r1.session_id) == r2.session_id


def test_a_resume_is_in_the_map_before_its_process_resumes(tmp_path):
    """Second review L1: a registry poll between the resume and the record's save must not see it as the earlier run."""
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    seen = []
    h.jobs.on_resume = lambda pid, created: seen.append(h.launcher.session_of_process(pid, created, r1.session_id))
    _, prepared = h.prepare(resume_from=first["launch_id"])
    h.commit(prepared)
    assert seen == [h.record(prepared["launch_id"]).session_id]


def test_a_launch_the_launcher_no_longer_keeps_is_no_longer_aliased(tmp_path):
    """Every state save rebuilds the map from the kept records (the oldest ended ones are dropped at MAX_RECORDS)."""
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    h.jobs.finish(r2.pid, result(r2.session_id))
    h.launcher.tick()
    with h.launcher._lock:
        h.launcher._records.pop(r2.launch_id)
        h.launcher._save_state()
    assert h.launcher.session_of_process(r2.pid, r2.created, r1.session_id) is None


def test_the_launcher_still_names_an_adopted_resume_after_a_restart(tmp_path):
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    h.launcher.close()
    h2 = H(tmp_path, jobs=h.jobs, clock=h.clock)
    assert h2.launcher.session_of_process(r2.pid, r2.created, r1.session_id) == r2.session_id
    # (review R4) already once the state is read, before the adoption pass saves it (a registry poll can come first)
    h2.launcher.close()
    h3 = H(tmp_path, jobs=h.jobs, clock=h.clock, start=False)
    h3.launcher._load_state()
    assert h3.launcher.session_of_process(r2.pid, r2.created, r1.session_id) == r2.session_id


def test_the_real_launcher_and_registry_together(tmp_path):
    """Over the fakes, end to end: the resume's file naming the resumed session is one run (the launch's); naming Z,
    one run (Z), never two."""
    h = H(tmp_path)
    r1, r2 = launch_and_resume(h)
    for named, want in ((r1.session_id, r2.session_id), (S_Z, S_Z)):
        folder = tmp_path / f"claude-{named[:4]}"
        a2.write_registry(folder, r2.pid, named, status="busy", kind="headless", proc_start=r2.created)
        ad = reg.ClaudeRegistryAdapter(folder, SALT, clock=lambda: NOW,
                                       liveness=a2.FakeLiveness({r2.pid: str(r2.created)}))
        collector.wire_owned_sessions({"claude.registry": ad}, h.launcher)
        assert runs_of(ad) == {rid(want)}


# --- the collector wires the launcher's answer into the main registry adapter ------------------------------------------------
@pytest.mark.parametrize("wrap", [False, True])
def test_the_collector_wires_owned_sessions_into_the_main_registry(tmp_path, wrap):
    from core.agents.adapters import claude_3p
    main = reg.ClaudeRegistryAdapter(tmp_path / "claude", SALT)
    wrapped = claude_3p.MultiRootRegistry(main, claude_3p.RootWatch(tmp_path / "3p"), lambda root: None)
    adapters = {"claude.registry": wrapped if wrap else main}

    class L:
        def session_of_process(self, pid, created, named):
            return S_LAUNCH if pid == 7 else None
    collector.wire_owned_sessions(adapters, L())
    assert main.owned_session(7, 1, S_OTHER) == S_LAUNCH and main.owned_session(8, 1, S_OTHER) is None
    collector.wire_owned_sessions({}, L())  # no registry: nothing to wire, no error
    collector.wire_owned_sessions(adapters, None)  # no launcher: unchanged
    assert main.owned_session(7, 1, S_OTHER) == S_LAUNCH


def test_an_unusable_late_cwd_is_tried_and_counted_once(tmp_path):
    """Second review L2: the fill is tried once per session, so project_unusable counts the session once."""
    import agents_fixtures as fx
    from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
    root = tmp_path / "claude"
    first = fx.api_request(1, 1)
    first.pop("cwd")
    later = [dict(fx.user_prompt(n, n), cwd="relative\\folder") for n in (2, 3, 4)]
    fx.write_jsonl(fx.main_path(root, fx.SESSION), [first, *later])
    ad = ClaudeTranscriptAdapter(root, SALT, clock=lambda: NOW)
    with Store(":memory:", SALT) as store:
        ingest_once(ad, store)
    assert ad.stats.project_unusable == 1


def test_uuid_shape_of_the_fixture_sessions():
    for s in (S_LAUNCH, S_OTHER, S_Z, S_USER):
        assert str(uuid.UUID(s)) == s
