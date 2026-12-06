"""wi-q: a loop's eval and grader sessions (cwd in `<store folder>\\launch\\loops\\<run id>\\work`, at any depth) count under
the loop repo's project, the loop row's own (loop_wiring._project_label), live (the Claude adapters, through the
collector's LaunchFold.loops) and for rows already stored (tools/agents_backfill.py --refold, with the store's own loop
run.started for a run pruned from the launcher's state file). Temp dirs, temp stores and temp state files only: never the
real store, launches.json or LOCALAPPDATA."""

import importlib.util
import json
import os
from pathlib import Path

import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import agents_settings as st
from core.agents import collector, launcher, loop_wiring, projects, schema, winsec
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

spec = importlib.util.spec_from_file_location("agents_backfill_wi_q", ROOT / "tools" / "agents_backfill.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

B = "\\"
LOOPS = B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "agents", "launch", "loops"])
REPO = B.join(["C:", "synthetic", "Loop Repo"])
RUN = "0d1e2f30-4a5b-4c6d-8e7f-a0b1c2d3e4f5"  # a loop run id (a UUID, as loop_wiring makes them)
PRUNED = "5f4e3d2c-1b0a-4987-8654-3210fedcba98"  # a run the state file no longer holds (MAX_RUNS_KEPT)
UNKNOWN = "99999999-9999-4999-8999-999999999999"  # a run nobody knows
SLOT = "mc-loop-scratch-slot-0"
S_WORK, S_SLOT, S_UNKNOWN, S_OUT = fx.SESSION, fx.SESSION2, fx.SESSION3, "44444444-4444-4444-8444-444444444444"
S_PRUNED = "55555555-5555-4555-8555-555555555555"


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))
    return tmp_path


class Runs:
    """runs() for a LoopFold, counting the calls (it must be asked only for a path in a run's work folder)."""

    def __init__(self, mapping=None):
        self.mapping = {RUN: REPO} if mapping is None else mapping
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.mapping


def fold(root=LOOPS, mapping=None, wt_root=None):
    runs = Runs(mapping)
    return projects.LaunchFold(wt_root, lambda: {}, loops=projects.LoopFold(root, runs)), runs


# --- 1. the fold, as string work ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tail", [["work"], ["work", "sub"], ["work", SLOT], ["work", SLOT, "deeper", "x"],
                                  ["work", ".claude", "worktrees", "side"]])
def test_a_loop_work_folder_at_any_depth_folds_into_the_loop_repo(tail):
    launch, runs = fold()
    path = B.join([LOOPS, RUN, *tail])
    assert projects.launch_repo_path(path, launch) == REPO and runs.calls == 1
    assert projects.loop_run_of(path, launch) == RUN
    salt = Salt.fixed()  # the very hash the loop row's run.started carries (loop_wiring._project_label)
    assert salt.hash(projects.project_key(projects.launch_repo_path(path, launch))) == projects.project_hash_of(REPO,
                                                                                                                salt.hash)


@pytest.mark.parametrize("path", [
    "c:/users/someone/appdata/local/missioncontrol/AGENTS/Launch/LOOPS/" + RUN.upper() + "/WORK",
    "C:\\\\Users\\Someone\\AppData\\Local\\MissionControl\\agents\\launch\\loops\\\\" + RUN + "\\work\\",
    "C:/Users/Someone/AppData/Local/MissionControl/agents/launch/loops/" + RUN + "/Work/" + SLOT,
])
def test_case_and_separators_are_handled_as_the_other_folds_handle_them(path):
    launch, _ = fold()
    assert projects.launch_repo_path(path, launch) == REPO
    other_case, _ = fold(root="c:/USERS/someone/appdata/local/missioncontrol/agents/launch/loops//")
    assert projects.launch_repo_path(path, other_case) == REPO


def test_a_posix_root_keeps_its_case():
    root = "/home/someone/.local/share/MissionControl/agents/launch/loops"
    launch, _ = fold(root=root)
    assert projects.launch_repo_path(root + "//" + RUN + "/work/", launch) == REPO
    for path in (root.replace("MissionControl", "missioncontrol") + "/" + RUN + "/work",
                 root + "/" + RUN + "/Work",
                 root + "/" + RUN.upper() + "/work",  # a POSIX run id is matched as written (UUIDs are lower case)
                 B.join([LOOPS, RUN, "work"])):  # a Windows path never matches a POSIX root
        assert projects.launch_repo_path(path, launch) is path


def test_a_unc_root_folds_its_own_loops_only():
    launch, _ = fold(root="\\\\srv\\Share\\MC\\agents\\launch\\loops")
    assert projects.launch_repo_path("//SRV/share/mc/AGENTS/launch/loops/" + RUN + "/work/x", launch) == REPO
    other = "\\\\srv\\other\\MC\\agents\\launch\\loops\\" + RUN + "\\work"
    assert projects.launch_repo_path(other, launch) is other
    drive, _ = fold(root="c:\\mc\\loops")
    unc = "\\\\c:\\mc\\loops\\" + RUN + "\\work"  # a UNC server spelled like the root's drive
    assert projects.launch_repo_path(unc, drive) is unc


def test_an_unknown_run_id_stays_its_own_project():
    launch, runs = fold()
    path = B.join([LOOPS, UNKNOWN, "work"])
    assert projects.launch_repo_path(path, launch) is path and runs.calls == 1
    assert projects.loop_run_of(path, launch) == UNKNOWN  # still a loop work folder, by its text


LOOK_ALIKES = [
    B.join([LOOPS, RUN]),  # the run folder itself
    B.join([LOOPS, RUN]) + B,
    *(B.join([LOOPS, RUN, *sib]) for sib in (["exports"], ["out"], ["notes"], ["temp"], ["temp", "temp"],
                                              ["temp", "local"], ["exports", "work"], ["work2"], ["works"], ["wor"])),
    B.join([LOOPS, RUN, "out", RUN, "work"]),
    LOOPS, LOOPS + B,  # the root itself
    B.join([LOOPS + "2", RUN, "work"]),  # a look-alike root
    B.join([LOOPS + "-old", RUN, "work"]),
    B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "agents", "launch", RUN, "work"]),  # parent
    B.join(["C:", "Other", "agents", "launch", "loops", RUN, "work"]),  # outside
    B.join([LOOPS, "x", "work"]),  # not a run id
    B.join([LOOPS, RUN[:-1], "work"]),  # 35 characters
    B.join([LOOPS, RUN + "0", "work"]),
    B.join([LOOPS, RUN.replace("-", ""), "work"]),  # no hyphens
    B.join([LOOPS, RUN.replace("a", "g", 1), "work"]),  # not hex
    B.join([LOOPS, "work", RUN]),  # the other way round
    B.join([LOOPS, "sub", RUN, "work"]),  # one level too deep
    "\\\\server\\share\\Users\\Synth\\AppData\\Local\\MissionControl\\agents\\launch\\loops\\" + RUN + "\\work",
    B.join(["Users", "Someone", "agents", "launch", "loops", RUN, "work"]),  # relative
    B.join([LOOPS, RUN, "work", "..", "..", UNKNOWN, "work"]),  # a `..` segment: no project at all
    B.join([LOOPS, RUN, "wo\x07rk"]),  # a control character
    None, 5, "",
]


@pytest.mark.parametrize("path", LOOK_ALIKES)
def test_paths_that_only_look_similar_never_fold_and_never_ask_for_the_runs(path):
    launch, runs = fold()
    assert projects.launch_repo_path(path, launch) is path and runs.calls == 0


def test_a_repo_folder_that_names_no_project_does_not_replace_the_path():
    launch, _ = fold(mapping={RUN: "relative" + B + "repo"})
    path = B.join([LOOPS, RUN, "work"])
    assert projects.launch_repo_path(path, launch) is path


@pytest.mark.parametrize("root", [None, "", "relative" + B + "loops", "C:" + B + ".." + B + "loops", 7])
def test_an_unusable_root_folds_nothing(root):
    launch, runs = fold(root=root)
    path = B.join([LOOPS, RUN, "work"])
    assert projects.launch_repo_path(path, launch) is path and runs.calls == 0
    assert projects.loop_run_of(path, launch) is None


def test_the_worktree_fold_and_the_loop_fold_work_side_by_side():
    wt_root = B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "worktrees"])
    rdir, other_repo = "h-" + "0" * 16, B.join(["C:", "synthetic", "Other"])
    runs = Runs()
    both = projects.LaunchFold(wt_root, lambda: {rdir: other_repo}, loops=projects.LoopFold(LOOPS, runs))
    assert projects.launch_repo_path(B.join([wt_root, rdir, "loop-x-1"]), both) == other_repo and runs.calls == 0
    assert projects.launch_repo_path(B.join([LOOPS, RUN, "work"]), both) == REPO
    plain = projects.LaunchFold(wt_root, lambda: {rdir: other_repo})  # wi-p's fold alone: loops stay as they are
    path = B.join([LOOPS, RUN, "work"])
    assert projects.launch_repo_path(path, plain) is path and projects.loop_run_of(path, plain) is None
    assert projects.loop_run_of(path, None) is None and projects.launch_repo_path(path, None) is path


# --- 2. the state file reader -------------------------------------------------------------------------------------------
def state_doc(*runs, fmt=loop_wiring.STATE_FORMAT) -> dict:
    """A launcher state file as Launcher._save_state writes it, with LoopRun.saved records (meta keys at the top)."""
    return {"version": 1, "records": [], "last_versions": {}, "last_repos": None, "requests": [], "wiped": [],
            "loops": {"format": fmt, "pins": {}, "versions": {}, "looks": {},
                      "runs": [{"run_id": run_id, "repo_id": "h:" + "a" * 16, "repo_path": path, "repo_name": "Loop",
                                "runner": {}, "children": {}} for run_id, path in runs]}}


def write_state(launch_dir: Path, doc) -> Path:
    path = launch_dir / launcher.STATE_FILE
    data = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    st._write(path, data)  # the launcher's own writer: private, atomic
    return path


def store_folder(tmp_path) -> Path:
    # not the env's default store folder: that one's mutex name is the real collector's (a test must never take it)
    folder = tmp_path / "store" / "agents"
    collector.ensure_private_dir(folder)
    collector.ensure_private_dir(folder / launcher.LAUNCH_DIR)
    return folder


def test_the_reader_keeps_only_strict_runs(tmp_path):
    folder = store_folder(tmp_path)
    path = folder / launcher.LAUNCH_DIR / launcher.STATE_FILE
    assert loop_wiring.saved_run_repos(path) == {}  # absent
    doc = state_doc((RUN, REPO), (RUN.upper(), "C:/x"), ("not-a-uuid", REPO), (PRUNED, 7), (PRUNED, None))
    doc["loops"]["runs"] += ["x", None, {"repo_path": REPO}, {"run_id": RUN + "0", "repo_path": REPO}]
    for n, (key, bad) in enumerate((("repo_id", "h:short"), ("repo_id", None), ("runner", None), ("runner", []),
                                    ("children", None), ("children", []))):  # review 3: _run_from's cheap checks
        record = dict(state_doc((f"{n}{UNKNOWN[1:]}", REPO))["loops"]["runs"][0], **{key: bad})
        doc["loops"]["runs"].append({k: v for k, v in record.items() if v is not None})
    write_state(path.parent, doc)
    assert loop_wiring.saved_run_repos(path) == {RUN: REPO}
    for broken in (state_doc((RUN, REPO), fmt=2), {"version": 1}, {"loops": {"format": 1, "runs": {}}}, {"loops": []}):
        write_state(path.parent, broken)
        assert loop_wiring.saved_run_repos(path) == {}  # a state file without (readable) loops: no runs
    for failed in (b"{not json", b"[1, 2]", b"\xff\xfe", json.dumps(state_doc((RUN, REPO))).encode()[:-3]):
        write_state(path.parent, failed)
        assert loop_wiring.saved_run_repos(path) is None  # unreadable: the caller keeps what it had


def test_the_reader_follows_the_launchers_private_file_rules(tmp_path, monkeypatch):
    folder = store_folder(tmp_path)
    path = write_state(folder / launcher.LAUNCH_DIR, state_doc((RUN, REPO)))
    assert loop_wiring.saved_run_repos(path, check=lambda p: None) == {RUN: REPO}

    def not_private(p):
        raise winsec.NotPrivate("shared")
    assert loop_wiring.saved_run_repos(path, check=not_private) is None
    folder_path = folder / launcher.LAUNCH_DIR / "dir"
    folder_path.mkdir()
    assert loop_wiring.saved_run_repos(folder_path) is None  # not a regular file
    assert loop_wiring.saved_run_repos(path) == {RUN: REPO}
    data = json.dumps(state_doc((RUN, REPO))).encode()
    write_state(folder / launcher.LAUNCH_DIR, data + b" " * 64)  # valid JSON, then padding past the limit (review 1)
    monkeypatch.setattr(loop_wiring, "STATE_MAX_BYTES", len(data) + 16)
    assert loop_wiring.saved_run_repos(path) is None  # too big, even though its first bytes parse
    monkeypatch.setattr(loop_wiring, "STATE_MAX_BYTES", len(data) + 64)
    assert loop_wiring.saved_run_repos(path) == {RUN: REPO}  # exactly at the limit: read
    # R-Q-3: a file that grows after the size check is refused by the capped read too (its first bytes still parse)
    monkeypatch.setattr(loop_wiring, "STATE_MAX_BYTES", len(data) + 16)
    real_getsize = os.path.getsize
    monkeypatch.setattr(os.path, "getsize", lambda p: 0 if Path(p) == path else real_getsize(p))
    assert loop_wiring.saved_run_repos(path) is None


# --- 3. the collector's fold: the launcher's loops root and its state file ------------------------------------------------
def test_the_collector_fold_takes_the_launchers_loops_root_and_follows_the_state_file(tmp_path, monkeypatch):
    folder = store_folder(tmp_path)
    launch_dir = folder / launcher.LAUNCH_DIR
    launch = collector.launch_fold(folder, {"LOCALAPPDATA": str(tmp_path / "lad")})
    work = str(launch_dir / loop_wiring.LOOPS_DIR / RUN / "work")
    assert launch.loops is not None and projects.loop_run_of(work, launch) == RUN
    assert projects.launch_repo_path(work, launch) is work  # no state file yet: no runs
    write_state(launch_dir, state_doc((RUN, REPO)))
    assert projects.launch_repo_path(work, launch) == REPO
    reads = []
    real = loop_wiring.saved_run_repos
    monkeypatch.setattr(loop_wiring, "saved_run_repos", lambda path: reads.append(1) or real(path))
    for _ in range(3):
        assert projects.launch_repo_path(work + B + SLOT, launch) == REPO
    assert reads == []  # an unchanged file is not read again
    moved = B.join(["C:", "synthetic", "Loop Moved"])
    write_state(launch_dir, state_doc((RUN, moved), (UNKNOWN, REPO)))
    assert projects.launch_repo_path(work, launch) == moved and reads == [1]  # a changed file is read again
    write_state(launch_dir, state_doc())  # the run pruned: its work folder is its own project again
    assert projects.launch_repo_path(work, launch) is work
    write_state(launch_dir, state_doc((RUN, REPO)))
    assert projects.launch_repo_path(work, launch) == REPO
    (launch_dir / launcher.STATE_FILE).unlink()  # gone: no runs
    assert projects.launch_repo_path(work, launch) is work
    elsewhere = str(tmp_path / "other" / "agents" / "launch" / "loops" / RUN / "work")
    write_state(launch_dir, state_doc((RUN, REPO)))
    assert projects.launch_repo_path(elsewhere, launch) is elsewhere  # another store folder's loops


def test_a_failed_read_of_the_state_file_keeps_the_last_runs_and_is_retried(tmp_path, monkeypatch):
    folder = store_folder(tmp_path)
    launch_dir = folder / launcher.LAUNCH_DIR
    launch = collector.launch_fold(folder, {"LOCALAPPDATA": str(tmp_path / "lad")})
    work = str(launch_dir / loop_wiring.LOOPS_DIR / RUN / "work")
    write_state(launch_dir, state_doc((RUN, REPO)))
    assert projects.launch_repo_path(work, launch) == REPO
    moved = B.join(["C:", "synthetic", "Loop Moved"])
    write_state(launch_dir, state_doc((RUN, moved)))
    real, answers = loop_wiring.saved_run_repos, [None]
    monkeypatch.setattr(loop_wiring, "saved_run_repos", lambda path: answers.pop() if answers else real(path))
    assert projects.launch_repo_path(work, launch) == REPO  # the failed read: the last good runs
    assert projects.launch_repo_path(work, launch) == moved  # the same stamp is read again, and now it works
    write_state(launch_dir, b"{half")  # a broken file keeps the last good runs too
    monkeypatch.setattr(loop_wiring, "saved_run_repos", real)
    assert projects.launch_repo_path(work, launch) == moved


def test_a_same_size_rewrite_with_the_old_mtime_is_still_read_again(tmp_path):
    # R-Q-2b: the stamp's ctime part. The launcher's writer replaces the file (a new file), so its ctime changes even
    # when the size and a restored mtime do not
    folder = store_folder(tmp_path)
    launch_dir = folder / launcher.LAUNCH_DIR
    launch = collector.launch_fold(folder, {"LOCALAPPDATA": str(tmp_path / "lad")})
    work = str(launch_dir / loop_wiring.LOOPS_DIR / RUN / "work")
    path = write_state(launch_dir, state_doc((RUN, REPO)))
    assert projects.launch_repo_path(work, launch) == REPO
    before = os.stat(path)
    same_size = REPO[:-1] + "X"
    write_state(launch_dir, state_doc((RUN, same_size)))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    if after.st_ctime_ns == before.st_ctime_ns:
        pytest.skip("this file system gave the replaced file the same ctime")
    assert projects.launch_repo_path(work, launch) == same_size


def test_the_real_loop_wiring_state_file_and_run_started_agree_with_the_fold(tmp_path):
    """End to end with the C5b harness: a real loop started by the wiring (fake jobs, no eval run), its saved state file
    and its run.started; the fold of its work folder hashes to that run.started's project_label."""
    from loop_wiring_harness import LH, RunJobs, SALT_OF
    jobs = RunJobs()
    jobs.hold_evals = True
    h = LH(tmp_path, jobs=jobs)
    run_id = h.start_loop()
    launch = collector.launch_fold(h.store_dir, {"LOCALAPPDATA": str(tmp_path / "lad")})
    work = str(h.store_dir / launcher.LAUNCH_DIR / loop_wiring.LOOPS_DIR / run_id / "work")
    folded = projects.launch_repo_path(work + B + SLOT, launch)
    assert folded == str(h.loop)
    started = [e for e in h.events if e["type"] == "run.started" and e["run_id"] == run_id]
    assert len(started) == 1 and started[0]["source"]["native_id"] == f"loop:{run_id}:run.started"
    assert SALT_OF.hash(projects.project_key(folded)) == started[0]["data"]["project_label"]
    salt = Salt.fixed()
    with Store(tmp_path / "events.sqlite3", salt) as store:  # the store's own mapping, for a pruned run
        store.append(h.events)
        assert bf.loop_hashes(store) == {run_id: started[0]["data"]["project_label"]}
        assert started[0]["data"]["project_label"] in bf.launch_keep(store, tmp_path / "none", salt)
    h.launcher.close()


def test_the_collector_gives_the_loop_fold_to_both_claude_adapters(tmp_path):
    launch = collector.launch_fold(store_folder(tmp_path), {"LOCALAPPDATA": str(tmp_path / "lad")})
    adapters, _ = collector.build_claude_adapters(tmp_path / "claude", tmp_path / "cdata", Salt.fixed(), titles=None,
                                                  suggest=None, base_3p=None, lab=None, launch=launch)
    assert adapters["claude.transcript"].launch_fold.loops is launch.loops
    assert adapters["claude.desktop-index"].launch_fold.loops is launch.loops


# --- 4. the adapters ------------------------------------------------------------------------------------------------------
def session(root: Path, sid: str, cwd: str, n: int) -> None:
    records = [fx.envelope("user", n, n, session=sid, cwd=cwd, message={"role": "user", "content": fx.SYNTH_TEXT}),
               fx.assistant(n + 1, n + 1, f"msg_01XFDUDYJgAACzvnptvVoY{n:02d}", stop="end_turn", session=sid, cwd=cwd)]
    fx.write_jsonl(fx.main_path(root, sid, f"P{n}"), records)


SIDS = (S_WORK, S_SLOT, S_UNKNOWN, S_OUT, S_PRUNED)


def loop_tree(root: Path, loops: str = LOOPS) -> Path:
    session(root, S_WORK, B.join([loops, RUN, "work"]), 10)
    session(root, S_SLOT, B.join([loops, RUN, "work", SLOT]), 20)
    session(root, S_UNKNOWN, B.join([loops, UNKNOWN, "work"]), 30)
    session(root, S_OUT, B.join([loops, RUN, "out"]), 40)  # a sibling of work: never folded
    session(root, S_PRUNED, B.join([loops, PRUNED, "work", SLOT]), 50)
    return root


def labels(store) -> dict:
    sid_of = {schema.make_run_id("claude-code", sid): sid for sid in SIDS}
    got = {sid_of[e["run_id"]]: e["data"].get("project_label") for e in store.iter_events()
           if e["type"] == "run.started" and e["run_id"] in sid_of}
    assert len(got) == len(SIDS)
    return got


class Untouched:
    """os.stat / lstat / listdir / scandir, os.path's exists / lexists / isfile / isdir / islink (C functions on Windows
    that never call os.stat) and open, refusing (and noting) any path under the loops root: the fold is string work."""

    def __init__(self, monkeypatch, root: str):
        import builtins
        import io
        self.root, self.hits = os.path.normcase(str(root)), []
        for name in ("stat", "lstat", "listdir", "scandir"):
            monkeypatch.setattr(os, name, self._guard(getattr(os, name), name))
        for name in ("exists", "lexists", "isfile", "isdir", "islink"):
            monkeypatch.setattr(os.path, name, self._guard(getattr(os.path, name), name))
        guarded_open = self._guard(builtins.open, "open")
        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(io, "open", guarded_open)

    def _guard(self, real, name):
        def guarded(path=".", *a, **kw):
            text = os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else ""
            if os.path.normcase(text).startswith(self.root):
                self.hits.append(name)
                raise PermissionError("the loops folder must never be touched")
            return real(path, *a, **kw)
        return guarded


def test_sessions_in_a_loops_work_folder_carry_the_loop_repos_project(tmp_path, monkeypatch):
    salt = Salt.fixed()
    home = loop_tree(tmp_path / "claude")
    noted = []
    adapter = ClaudeTranscriptAdapter(home, salt, suggest=lambda h, path: noted.append((h, path)))
    adapter.launch_fold, runs = fold()
    guard = Untouched(monkeypatch, LOOPS)
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        got = labels(store)
    assert guard.hits == []
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    assert got[S_WORK] == got[S_SLOT] == repo_hash
    for sid, tail in ((S_UNKNOWN, [UNKNOWN, "work"]), (S_OUT, [RUN, "out"]), (S_PRUNED, [PRUNED, "work", SLOT])):
        assert got[sid] == salt.hash(projects.project_key(B.join([LOOPS, *tail]))) != repo_hash
    assert adapter.stats.project_loop_folded == 2 and adapter.stats.project_launch_folded == 2
    assert adapter.stats.project_folded == 0
    assert {path for h, path in noted if h == repo_hash} == {REPO}  # the repo's folder, never "work" or a slot
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("events.sqlite3*"))
    for marker in (RUN, UNKNOWN, PRUNED, SLOT, "MissionControl", "Loop Repo", "loops"):
        assert marker.encode() not in raw


def test_without_the_loop_fold_the_adapter_hashes_the_work_folder_as_before(tmp_path):
    salt = Salt.fixed()
    adapter = ClaudeTranscriptAdapter(loop_tree(tmp_path / "claude"), salt)
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        got = labels(store)
    assert got[S_WORK] == salt.hash(projects.project_key(B.join([LOOPS, RUN, "work"])))
    assert adapter.stats.project_loop_folded == 0 == adapter.stats.project_launch_folded


def test_the_desktop_index_suggests_the_loop_repo_for_a_work_folder(tmp_path, monkeypatch):
    salt = Salt.fixed()
    noted = []
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, suggest=lambda h, path: noted.append((h, path)))
    adapter.launch_fold, _ = fold()
    guard = Untouched(monkeypatch, LOOPS)
    unknown = B.join([LOOPS, UNKNOWN, "work"])
    adapter._suggest({"cwd": B.join([LOOPS, RUN, "work", SLOT]), "worktreePath": unknown})
    assert guard.hits == []
    assert sorted(noted) == sorted([(projects.project_hash_of(REPO, salt.hash), REPO),
                                    (salt.hash(projects.project_key(unknown)), unknown)])


def test_a_collector_run_stores_an_eval_session_under_the_loop_repo(tmp_path, monkeypatch):
    env = {"LOCALAPPDATA": str(tmp_path / "lad")}
    folder = tmp_path / "mc" / "agents"  # its own mutex name: never the env's default store folder
    collector.ensure_private_dir(tmp_path / "mc")
    collector.ensure_private_dir(folder)
    collector.ensure_private_dir(folder / launcher.LAUNCH_DIR)
    write_state(folder / launcher.LAUNCH_DIR, state_doc((RUN, REPO)))
    loops = str(folder / launcher.LAUNCH_DIR / loop_wiring.LOOPS_DIR)
    home = loop_tree(tmp_path / "claude", loops)
    guard = Untouched(monkeypatch, loops)
    code = collector.main(["--once", "--no-channel", "--store", str(folder / "events.sqlite3"), "--secret-dir",
                           str(tmp_path / "mc"), "--claude-dir", str(home), "--claude-data-dir", str(tmp_path / "cdata")],
                          env=env)
    assert code == collector.EXIT_OK and guard.hits == []
    salt = Salt.load_or_create(folder)
    with Store(folder / "events.sqlite3", salt) as store:
        got = labels(store)
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    assert got[S_WORK] == got[S_SLOT] == repo_hash and repo_hash not in (got[S_UNKNOWN], got[S_OUT], got[S_PRUNED])
    raw = b"".join(p.read_bytes() for p in folder.glob("events.sqlite3*"))
    assert REPO.encode() not in raw and RUN.encode() not in raw and b"Loop Repo" not in raw


# --- 5. rows already stored: the refold -----------------------------------------------------------------------------------
def loop_started(run_id: str, project_label, *, source=launcher.SOURCE_KIND, kind=schema.AGENT_KIND_SCRIPT,
                 native=None) -> dict:
    """A loop's run.started as loop_wiring._loop_event builds it (launcher._event, the script agent kind)."""
    return schema.build_event("run.started", agent_kind=kind, native_key=native or f"loop:{run_id}:run.started",
                              ts="2026-11-20T10:00:00.000Z", observed_ts="2026-11-20T10:00:00.000Z", run_id=run_id,
                              data={k: v for k, v in {"script_name": "loop synthetic",
                                                      "project_label": project_label}.items() if v is not None},
                              source_kind=source, adapter_version=launcher.ADAPTER_VERSION, auth="internal")


def test_loop_hashes_take_only_the_launchers_own_loop_run_started(tmp_path):
    salt = Salt.fixed()
    good = "h:" + "1" * 16
    with Store(tmp_path / "events.sqlite3", salt) as store:
        store.append([loop_started(PRUNED, good),
                      loop_started(UNKNOWN, "h:" + "2" * 16, source="script.client"),  # not the launcher's
                      loop_started(RUN, "h:" + "3" * 16, native=f"launch:{RUN}"),  # not a loop's own native key
                      loop_started("0d1e2f30-4a5b-4c6d-8e7f-a0b1c2d3e4f6", None),  # no project
                      loop_started("0d1e2f30-4a5b-4c6d-8e7f-a0b1c2d3e4f7", "h:" + "4" * 16,
                                   kind="claude-code"),  # not the script agent kind
                      loop_started("0d1e2f30-4a5b-4c6d-8e7f-a0b1c2d3e4f8", "l:A user label")])  # a label, not a hash
        assert bf.loop_hashes(store) == {PRUNED: good}
    with pytest.raises(schema.SchemaError):  # every stored run id is a UUID already (the schema): no check of its own
        loop_started("loop-db059a51", good)


def stored_tree(tmp_path, salt):
    """A store and transcripts as adapter 1.6.0 stored them: every work-folder session on its folder's own hash."""
    folder = store_folder(tmp_path)
    loops = str(folder / launcher.LAUNCH_DIR / loop_wiring.LOOPS_DIR)
    home = loop_tree(tmp_path / "claude", loops)
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
    return folder, loops, home, path


def test_the_refold_moves_stored_work_folder_rows_and_maps_a_pruned_run_by_its_stored_hash(tmp_path, monkeypatch):
    salt = Salt.fixed()
    folder, loops, home, path = stored_tree(tmp_path, salt)
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    pruned_repo = B.join(["C:", "synthetic", "Old Loop"])
    pruned_hash = projects.project_hash_of(pruned_repo, salt.hash)
    write_state(folder / launcher.LAUNCH_DIR, state_doc((RUN, REPO)))  # PRUNED is gone from the state file
    guard = Untouched(monkeypatch, loops)
    with Store(path, salt) as store:
        store.append([loop_started(RUN, repo_hash), loop_started(PRUNED, pruned_hash)])
        before = labels(store)
        gen = store.rewrite_gen()
        launch = collector.launch_fold(folder, {"LOCALAPPDATA": str(tmp_path / "lad")})
        hashes = bf.loop_hashes(store)
        moves = {}
        dry = bf.refold(store, home, salt, dry_run=True, moves=moves, launch=launch, loops=hashes)
        assert dry["to_refold"] == 3 and dry["refolded"] == 0 and len(moves) == 3
        assert dry["loop_from_store"] == 1  # R-Q-4: the pruned run's one session, by its stored hash
        assert labels(store) == before and store.rewrite_gen() == gen
        # without the stored hashes the pruned run's session stays put
        plain = bf.refold(store, home, salt, dry_run=True, launch=launch)
        assert plain["to_refold"] == 2 and plain["loop_from_store"] == 0
        counts = bf.refold(store, home, salt, dry_run=False, launch=launch, loops=hashes)
        assert counts["refolded"] == 3 and store.rewrite_gen() == gen + 1
        after = labels(store)
        assert after == {**before, S_WORK: repo_hash, S_SLOT: repo_hash, S_PRUNED: pruned_hash}
        assert after[S_UNKNOWN] == before[S_UNKNOWN] and after[S_OUT] == before[S_OUT]
        assert bf.refold(store, home, salt, dry_run=False, launch=launch, loops=hashes)["to_refold"] == 0
        # a later refold without any loop mapping never moves the loop rows back: their hash is a launch repo's
        keep = bf.launch_keep(store, folder, salt)
        assert {repo_hash, pruned_hash} <= keep
        kept = bf.refold(store, home, salt, dry_run=True, keep=keep)
        assert kept["to_refold"] == 0 and kept["kept_launch"] == 3
    assert guard.hits == []


def test_a_stored_hash_never_overrides_the_state_files_path(tmp_path):
    salt = Salt.fixed()
    folder, _loops, home, path = stored_tree(tmp_path, salt)
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    write_state(folder / launcher.LAUNCH_DIR, state_doc((RUN, REPO)))
    launch = collector.launch_fold(folder, {"LOCALAPPDATA": str(tmp_path / "lad")})
    with Store(path, salt) as store:
        moves = {}
        bf.refold(store, home, salt, dry_run=True, moves=moves, launch=launch, loops={RUN: "h:" + "7" * 16})
        assert sorted(new for _old, new in moves.values()) == [repo_hash, repo_hash]


def test_the_refold_tool_carries_the_loop_fold_dry_run_writes_nothing(tmp_path, capsys):
    folder = store_folder(tmp_path)
    salt = Salt.load_or_create(folder)
    loops = str(folder / launcher.LAUNCH_DIR / loop_wiring.LOOPS_DIR)
    home = loop_tree(tmp_path / "claude", loops)
    path = folder / "events.sqlite3"
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    pruned_hash = projects.project_hash_of(B.join(["C:", "synthetic", "Old Loop"]), salt.hash)
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        store.append([loop_started(RUN, repo_hash), loop_started(PRUNED, pruned_hash)])
        before = labels(store)
    write_state(folder / launcher.LAUNCH_DIR, state_doc((RUN, REPO)))
    env = {"LOCALAPPDATA": str(tmp_path / "lad")}
    argv = ["--refold", "--store", str(path), "--claude-dir", str(home), "--antigravity-dir", str(tmp_path / "none")]
    snapshot = {p.name: p.read_bytes() for p in folder.glob("events.sqlite3*")}
    state_bytes = (folder / launcher.LAUNCH_DIR / launcher.STATE_FILE).read_bytes()
    assert bf.main([*argv, "--dry-run"], env=env) == 0
    out = capsys.readouterr().out
    assert out.startswith("dry run: ") and "to_refold=3" in out and "refolded=0" in out and "loop_from_store=1" in out
    assert {p.name: p.read_bytes() for p in folder.glob("events.sqlite3*")} == snapshot  # the dry run wrote nothing
    assert (folder / launcher.LAUNCH_DIR / launcher.STATE_FILE).read_bytes() == state_bytes
    assert bf.main(argv, env=env) == 0
    assert "refolded=3" in capsys.readouterr().out
    with Store(path, salt) as store:
        assert labels(store) == {**before, S_WORK: repo_hash, S_SLOT: repo_hash, S_PRUNED: pruned_hash}
    (folder / launcher.LAUNCH_DIR / launcher.STATE_FILE).unlink()  # a later run with no state file: nothing moves back
    assert bf.main(argv, env=env) == 0
    out2 = capsys.readouterr().out
    assert "to_refold=0" in out2
    assert (folder / launcher.LAUNCH_DIR / launcher.STATE_FILE).exists() is False
    for text in (out, out2):
        assert not any(v in text for v in (RUN, PRUNED, UNKNOWN, loops, REPO, "Loop Repo"))
    raw = b"".join(p.read_bytes() for p in folder.glob("events.sqlite3*"))
    assert REPO.encode() not in raw and b"Old Loop" not in raw and SLOT.encode() not in raw


def test_the_untouched_guard_itself_catches_a_stat_a_listing_and_a_scan(tmp_path, monkeypatch):
    work = tmp_path / "loops" / RUN / "work"
    work.mkdir(parents=True)
    guard = Untouched(monkeypatch, str(tmp_path / "loops"))
    touches = {"stat": lambda: os.stat(work), "lstat": lambda: os.lstat(work), "listdir": lambda: os.listdir(work),
               "scandir": lambda: os.scandir(work), "exists": lambda: os.path.exists(work),
               "lexists": lambda: os.path.lexists(work), "isfile": lambda: os.path.isfile(work / "f"),
               "isdir": lambda: os.path.isdir(work), "islink": lambda: os.path.islink(work),
               "open": lambda: open(work / "f", "w")}
    for touch in touches.values():
        with pytest.raises(PermissionError):
            touch()
    assert guard.hits == list(touches)
    assert os.stat(tmp_path).st_mode and os.path.isdir(tmp_path)  # anything else is untouched
