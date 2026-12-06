"""wi-p: sessions in MissionControl's own worktrees (a loop proposer's `loop-<run>-<seq>`, a launch's `mc-<id>`, at
`<worktrees root>\\h-<16 hex>\\<name>`) count under their launch repo's project, live (the Claude adapters, through the
collector's LaunchFold) and for rows already stored (tools/agents_backfill.py --refold). Temp dirs and temp stores only:
the root is always passed explicitly or through a temp env (the session shell sees a sandboxed LOCALAPPDATA)."""

import importlib.util
import json
from pathlib import Path

import agents_fixtures as fx
import pytest
from fastapi.testclient import TestClient
from helpers import ROOT

from core.agents import agents_settings as st
from core.agents import collector, launcher, projects, schema
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

spec = importlib.util.spec_from_file_location("agents_backfill_wi_p", ROOT / "tools" / "agents_backfill.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

B = "\\"
WT_ROOT = B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "worktrees"])
REPO = B.join(["C:", "synthetic", "Repo One"])
RID = "h:0123456789abcdef"  # a launch repo id (the salted hash the collector made when the repo was added)
RDIR = launcher.repo_dir_name(RID)  # h-0123456789abcdef
OTHER = "h-" + "f" * 16  # an id no launch repo has
LOOP = "loop-db059a51-19"
MC = "mc-0110dce9"
S_LOOP, S_MC, S_UNKNOWN = fx.SESSION, fx.SESSION2, fx.SESSION3
S_REPO = "44444444-4444-4444-8444-444444444444"


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))
    return tmp_path


class Repos:
    """repos() for a LaunchFold, counting the calls (it must be asked only for a path inside the root)."""

    def __init__(self, mapping=None):
        self.mapping = {RDIR: REPO} if mapping is None else mapping
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.mapping


def fold(root=WT_ROOT, mapping=None):
    repos = Repos(mapping)
    return projects.LaunchFold(root, repos), repos


def key_of(path, launch):
    return projects.project_key(projects.launch_repo_path(path, launch))


# --- 1. the fold, as string work ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tail", [
    [LOOP], [MC], [LOOP, "sub", "deeper"], [MC, "frontend", "src"],
    [LOOP, ".claude", "worktrees", "side"],  # a side session inside a proposer's worktree: still the launch repo
])
def test_a_loop_or_mc_worktree_at_any_depth_folds_into_its_launch_repo(tail):
    launch, repos = fold()
    path = B.join([WT_ROOT, RDIR, *tail])
    assert projects.launch_repo_path(path, launch) == REPO and repos.calls == 1
    assert key_of(path, launch) == projects.project_key(REPO)
    salt = Salt.fixed()  # the same hash the launcher stores as run.launched's project (launcher._repo_project)
    assert salt.hash(key_of(path, launch)) == projects.project_hash_of(REPO, salt.hash)


@pytest.mark.parametrize("path", [
    "c:/users/someone/appdata/local/missioncontrol/" "WORKTREES/H-0123456789" "ABCDEF/Loop-DB059A51-19",
    "C:\\\\Users\\Someone\\AppData\\Local\\MissionControl\\worktrees\\\\h-0123456789abcdef\\loop-1\\",
    "C:/Users/Someone/AppData/Local/Mission" "Control/worktrees/" "h-0123456789abcdef/" + MC,
])
def test_case_and_separators_are_handled_as_the_side_session_fold_handles_them(path):
    launch, _ = fold()
    assert projects.launch_repo_path(path, launch) == REPO
    other_root, _ = fold(root="c:/USERS/someone/appdata/local/missioncontrol/worktrees//")
    assert projects.launch_repo_path(path, other_root) == REPO


def test_a_posix_root_keeps_its_case():
    root = "/home/someone/.local/share/MissionControl/worktrees"
    launch, _ = fold(root=root)
    assert projects.launch_repo_path(root + "//" + RDIR + "/" + LOOP + "/", launch) == REPO
    for path in (root.replace("MissionControl", "missioncontrol") + "/" + RDIR + "/" + LOOP,
                 root + "/H-0123456789ABCDEF/" + LOOP,
                 B.join([WT_ROOT, RDIR, LOOP])):  # a Windows path never matches a POSIX root
        assert projects.launch_repo_path(path, launch) is path


def test_a_unc_root_folds_its_own_worktrees():  # second review R-P-6
    launch, _ = fold(root="\\\\srv\\Share\\MissionControl\\worktrees")
    assert projects.launch_repo_path("//SRV/share/missioncontrol/WORKTREES/" + RDIR + "/" + LOOP + "/x", launch) == REPO
    assert projects.launch_repo_path("\\\\srv\\other\\MissionControl\\worktrees\\" + RDIR + "\\" + LOOP, launch) \
        .endswith(LOOP)  # another share


def test_the_same_segments_under_another_kind_of_root_never_fold():
    posix, _ = fold(root="/srv/mc/worktrees")
    unc = "\\\\srv\\mc\\worktrees\\" + RDIR + "\\" + LOOP  # a UNC path with the very same segments
    assert projects.launch_repo_path(unc, posix) is unc
    assert projects.launch_repo_path("/srv/mc/worktrees/" + RDIR + "/" + LOOP, posix) == REPO
    drive, _ = fold(root="c:\\mc\\worktrees")
    unc = "\\\\c:\\mc\\worktrees\\" + RDIR + "\\" + LOOP  # a UNC server spelled like the root's drive
    assert projects.launch_repo_path(unc, drive) is unc


def test_an_unknown_launch_repo_id_stays_its_own_project():
    launch, repos = fold()
    path = B.join([WT_ROOT, OTHER, LOOP])
    assert projects.launch_repo_path(path, launch) is path and repos.calls == 1
    assert key_of(path, launch) == projects.project_key(path) != projects.project_key(REPO)


@pytest.mark.parametrize("path", [
    B.join(["C:", "Other", "MissionControl", "worktrees", RDIR, LOOP]),  # outside the root
    B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "worktrees2", RDIR, LOOP]),  # sibling root
    B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "worktrees-old", RDIR, LOOP]),
    B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", RDIR, LOOP]),  # the root's parent
    B.join([WT_ROOT, "h-0123456789abcde", LOOP]),  # 15 hex
    B.join([WT_ROOT, "h-0123456789abcdef0", LOOP]),  # 17 hex
    B.join([WT_ROOT, "h-0123456789abcdeg", LOOP]),  # not hex
    B.join([WT_ROOT, "h:0123456789abcdef", LOOP]),  # the id itself, not its folder name
    B.join([WT_ROOT, "x-0123456789abcdef", LOOP]),
    B.join([WT_ROOT, "h-", LOOP]),
    B.join([WT_ROOT, LOOP, RDIR]),  # the h-folder one level too deep
    WT_ROOT,  # the root itself
    WT_ROOT + B,
    B.join([WT_ROOT, RDIR]),  # the h-folder itself, no name below it
    B.join([WT_ROOT, RDIR]) + B,
    "\\\\server\\share\\Users\\Synth\\AppData\\Local\\MissionControl\\worktrees\\" + RDIR + "\\" + LOOP,  # a UNC twin
    B.join(["Users", "Someone", "AppData", "Local", "MissionControl", "worktrees", RDIR, LOOP]),  # relative
    B.join([WT_ROOT, RDIR, LOOP, "..", "..", OTHER, "x"]),  # a `..` segment: no project at all
    B.join([WT_ROOT, RDIR, "lo\x07op"]),  # a control character
    None, 5, "",
])
def test_paths_that_only_look_similar_never_fold_and_never_ask_for_the_repos(path):
    launch, repos = fold()
    assert projects.launch_repo_path(path, launch) is path and repos.calls == 0


def test_a_repo_folder_that_names_no_project_does_not_replace_the_path():
    launch, _ = fold(mapping={RDIR: "relative" + B + "repo"})
    path = B.join([WT_ROOT, RDIR, LOOP])
    assert projects.launch_repo_path(path, launch) is path


@pytest.mark.parametrize("root", [None, "", "relative" + B + "worktrees", "C:" + B + ".." + B + "x", 7])
def test_an_unusable_root_folds_nothing(root):
    launch, repos = fold(root=root)
    path = B.join([WT_ROOT, RDIR, LOOP])
    assert projects.launch_repo_path(path, launch) is path and repos.calls == 0


@pytest.mark.parametrize("path", [
    REPO, B.join([REPO, "src"]), B.join([REPO, ".claude", "worktrees", "side"]),
    B.join(["C:", "Users", "Someone", "AppData", "Local", "MissionControl", "agents", "launch", "loops", "x", "work"]),
])
def test_the_side_session_fold_and_plain_repos_are_unchanged(path):
    launch, _ = fold()
    assert projects.launch_repo_path(path, launch) is path
    assert projects.launch_repo_path(path, None) is path
    assert key_of(path, launch) == projects.project_key(path)
    assert projects.launch_repo_path(B.join([WT_ROOT, RDIR, LOOP]), None).endswith(LOOP)  # no fold: as before


# --- 2. the collector's fold: the launcher's root and its repos file ------------------------------------------------------
def save_repos(folder: Path, *repos):
    launcher.save_settings(folder / launcher.SETTINGS_FILE, launcher.LaunchSettings(repos=tuple(repos)))


def store_folder(tmp_path) -> tuple[Path, dict]:
    env = {"LOCALAPPDATA": str(tmp_path / "lad")}
    # not the env's default store folder: that one's mutex name is the real collector's (a test must never take it)
    folder = tmp_path / "store" / "agents"
    collector.ensure_private_dir(folder)
    return folder, env


def test_the_collector_fold_reads_the_launchers_root_and_its_repos_and_follows_changes(tmp_path, monkeypatch):
    folder, env = store_folder(tmp_path)
    root = launcher.default_worktrees_root(env)
    assert root == tmp_path / "lad" / "MissionControl" / "worktrees"
    launch = collector.launch_fold(folder, env)
    mc = launcher.worktree_for(root, RID, "0110dce9-0000-4000-8000-000000000000")  # where the launcher puts mc-
    loop = str(root / launcher.repo_dir_name(RID) / LOOP / "sub")  # where loop_wiring._new_child puts a proposer
    assert projects.launch_repo_path(mc, launch) is mc  # no settings file yet: no repos
    save_repos(folder, launcher.Repo(RID, REPO, "Repo One"))
    assert projects.launch_repo_path(mc, launch) == REPO and projects.launch_repo_path(loop, launch) == REPO
    loads = []
    real = launcher.load_settings
    monkeypatch.setattr(launcher, "load_settings", lambda path: loads.append(1) or real(path))
    for _ in range(3):
        assert projects.launch_repo_path(loop, launch) == REPO
    assert loads == []  # an unchanged file is not read again
    moved = B.join(["C:", "synthetic", "Repo Moved"])
    save_repos(folder, launcher.Repo(RID, moved, "Renamed"), launcher.Repo("h:" + "e" * 16, REPO, "Other"))
    assert projects.launch_repo_path(loop, launch) == moved and loads == [1]  # a changed file is read again
    save_repos(folder)  # the repo removed: its worktrees are their own projects again (as before wi-p)
    assert projects.launch_repo_path(loop, launch) is loop
    (folder / launcher.SETTINGS_FILE).write_text("{not json", encoding="utf-8")  # a broken file: no repos
    assert projects.launch_repo_path(loop, launch) is loop
    (folder / launcher.SETTINGS_FILE).unlink()
    assert projects.launch_repo_path(loop, launch) is loop
    save_repos(folder, launcher.Repo(RID, REPO, "Repo One"))
    assert projects.launch_repo_path(loop, launch) == REPO
    elsewhere = str(tmp_path / "other" / "MissionControl" / "worktrees" / launcher.repo_dir_name(RID) / LOOP)
    assert projects.launch_repo_path(elsewhere, launch) is elsewhere  # another LOCALAPPDATA's root


def test_a_failed_read_of_the_launch_settings_keeps_the_last_repos_and_is_retried(tmp_path, monkeypatch):
    # second review R-P-2: an "invalid" answer (a sharing violation, a half-written file) records no stamp
    folder, env = store_folder(tmp_path)
    loop = str(launcher.default_worktrees_root(env) / RDIR / LOOP)
    launch = collector.launch_fold(folder, env)
    save_repos(folder, launcher.Repo(RID, REPO, "Repo One"))
    assert projects.launch_repo_path(loop, launch) == REPO
    moved = B.join(["C:", "synthetic", "Repo Moved"])
    save_repos(folder, launcher.Repo(RID, moved, "Moved"))
    real, answers = launcher.load_settings, ["invalid"]
    monkeypatch.setattr(launcher, "load_settings",
                        lambda path: launcher.LaunchSettings(status=answers.pop()) if answers else real(path))
    assert projects.launch_repo_path(loop, launch) == REPO  # the failed read: the last good repos
    assert projects.launch_repo_path(loop, launch) == moved  # the same stamp is read again, and now it works


def test_a_collector_run_stores_a_proposer_session_under_its_launch_repo(tmp_path):
    env = {"LOCALAPPDATA": str(tmp_path / "lad")}  # the worktrees root; the store is elsewhere (its own mutex name)
    folder = tmp_path / "mc" / "agents"
    collector.ensure_private_dir(tmp_path / "mc")
    collector.ensure_private_dir(folder)
    save_repos(folder, launcher.Repo(RID, REPO, "Repo One"))
    home = wt_tree(tmp_path / "claude", str(launcher.default_worktrees_root(env)))
    code = collector.main(["--once", "--no-channel", "--store", str(folder / "events.sqlite3"), "--secret-dir",
                           str(tmp_path / "mc"), "--claude-dir", str(home), "--claude-data-dir", str(tmp_path / "cdata")],
                          env=env)
    assert code == collector.EXIT_OK
    salt = Salt.load_or_create(folder)
    with Store(folder / "events.sqlite3", salt) as store:
        got = labels(store)
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    assert got[S_REPO] == got[S_LOOP] == got[S_MC] == repo_hash != got[S_UNKNOWN]


def test_the_collector_gives_its_fold_to_both_claude_adapters(tmp_path):
    launch, _ = fold()
    adapters, _ = collector.build_claude_adapters(tmp_path / "claude", tmp_path / "cdata", Salt.fixed(), titles=None,
                                                  suggest=None, base_3p=None, lab=None, launch=launch)
    assert adapters["claude.transcript"].launch_fold is launch and adapters["claude.desktop-index"].launch_fold is launch
    plain, _ = collector.build_claude_adapters(tmp_path / "claude", None, Salt.fixed(), titles=None, suggest=None,
                                               base_3p=None, lab=None)
    assert plain["claude.transcript"].launch_fold is None and "claude.desktop-index" not in plain


# --- 3. the adapters ------------------------------------------------------------------------------------------------------
def session(root: Path, sid: str, cwd: str, n: int) -> None:
    records = [fx.envelope("user", n, n, session=sid, cwd=cwd, message={"role": "user", "content": fx.SYNTH_TEXT}),
               fx.assistant(n + 1, n + 1, f"msg_01XFDUDYJgAACzvnptvVoY{n:02d}", stop="end_turn", session=sid, cwd=cwd)]
    fx.write_jsonl(fx.main_path(root, sid, f"P{n}"), records)


def wt_tree(root: Path, wt_root: str = WT_ROOT) -> Path:
    session(root, S_REPO, REPO, 10)
    session(root, S_LOOP, B.join([wt_root, RDIR, LOOP]), 20)
    session(root, S_MC, B.join([wt_root, RDIR, MC, "frontend"]), 30)
    session(root, S_UNKNOWN, B.join([wt_root, OTHER, "loop-0d123456-15"]), 40)
    return root


def labels(store) -> dict:
    """{session id: the stored run.started project_label} of the tree's four sessions."""
    sid_of = {schema.make_run_id("claude-code", sid): sid for sid in (S_REPO, S_LOOP, S_MC, S_UNKNOWN)}
    got = {sid_of[e["run_id"]]: e["data"].get("project_label") for e in store.iter_events()
           if e["type"] == "run.started" and e["run_id"] in sid_of}
    assert len(got) == 4
    return got


def test_sessions_in_launch_worktrees_carry_the_launch_repos_project(tmp_path):
    salt = Salt.fixed()
    home = wt_tree(tmp_path / "claude")
    noted = []
    adapter = ClaudeTranscriptAdapter(home, salt, suggest=lambda h, path: noted.append((h, path)))
    adapter.launch_fold, _ = fold()
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        got = labels(store)
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    assert {sid: got[sid] for sid in (S_REPO, S_LOOP, S_MC)} == {S_REPO: repo_hash, S_LOOP: repo_hash, S_MC: repo_hash}
    assert got[S_UNKNOWN] == salt.hash(projects.project_key(B.join([WT_ROOT, OTHER, "loop-0d123456-15"])))
    assert adapter.stats.project_launch_folded == 2 and adapter.stats.project_folded == 0
    # the suggestion for the repo's hash is the repo's folder, never a worktree's name
    assert {path for h, path in noted if h == repo_hash} == {REPO}
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("events.sqlite3*"))
    for marker in (LOOP, MC, RDIR, "MissionControl", "Repo One"):
        assert marker.encode() not in raw


def test_without_a_fold_the_adapter_hashes_the_worktree_as_before(tmp_path):
    salt = Salt.fixed()
    home = wt_tree(tmp_path / "claude")
    adapter = ClaudeTranscriptAdapter(home, salt)
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        got = labels(store)
    assert got[S_LOOP] == salt.hash(projects.project_key(B.join([WT_ROOT, RDIR, LOOP])))
    assert adapter.stats.project_launch_folded == 0


def test_the_desktop_index_suggests_the_launch_repo_for_a_worktree_folder(tmp_path):
    salt = Salt.fixed()
    noted = []
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, suggest=lambda h, path: noted.append((h, path)))
    adapter.launch_fold, _ = fold()
    adapter._suggest({"cwd": B.join([WT_ROOT, RDIR, MC]), "worktreePath": B.join([WT_ROOT, OTHER, LOOP])})
    unknown = B.join([WT_ROOT, OTHER, LOOP])
    assert sorted(noted) == sorted([(projects.project_hash_of(REPO, salt.hash), REPO),
                                    (salt.hash(projects.project_key(unknown)), unknown)])


# --- 4. the projects list: one row for the repo, its label covering the worktrees -----------------------------------------
def test_the_projects_list_has_one_row_for_the_repo_and_a_rename_covers_its_worktrees(tmp_path):
    from test_agents_a3b import app_for, signed  # the signed projects route over a temp store
    salt = Salt.fixed()
    adapter = ClaudeTranscriptAdapter(wt_tree(tmp_path / "claude"), salt)
    adapter.launch_fold, _ = fold()
    with Store(tmp_path / "src.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        events = list(store.iter_events())
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    unknown = salt.hash(projects.project_key(B.join([WT_ROOT, OTHER, "loop-0d123456-15"])))
    for name in ("Repo One", "Repo Two"):  # the repo's name, then a rename: one label covers its worktrees' sessions
        (tmp_path / name / "agents").mkdir(parents=True)
        app, _ = app_for(tmp_path / name, settings=st.with_label(st.AgentsSettings(), repo_hash, name), events=events)
        with TestClient(app) as client:
            body = signed(client, "GET", "/api/agents/projects?privacy=off").json()
        rows = {p["project_hash"]: p for p in body["projects"]}
        assert set(rows) == {repo_hash, unknown}
        assert rows[repo_hash]["runs"] == 3 and rows[repo_hash]["label"] == name and rows[unknown]["runs"] == 1


# --- 5. rows already stored: the refold -----------------------------------------------------------------------------------
def test_the_refold_moves_stored_worktree_rows_to_the_launch_repo_dry_run_first(tmp_path):
    salt = Salt.fixed()
    home = wt_tree(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)  # what adapter 1.5.0 stored
        before = labels(store)
        seqs = [r[0] for r in store._conn.execute("SELECT seq FROM events ORDER BY seq")]
        gen = store.rewrite_gen()
        launch, _ = fold()
        moves = {}
        dry = bf.refold(store, home, salt, dry_run=True, moves=moves, launch=launch)
        assert dry["to_refold"] == 2 and dry["refolded"] == 0 and dry["unchanged"] == 2
        assert labels(store) == before and store.rewrite_gen() == gen and len(moves) == 2
        assert bf.refold(store, home, salt, dry_run=True)["to_refold"] == 0  # no fold given: nothing to move
        counts = bf.refold(store, home, salt, dry_run=False, launch=launch)
        assert counts["refolded"] == 2 and store.rewrite_gen() == gen + 1
        after = labels(store)
        repo_hash = projects.project_hash_of(REPO, salt.hash)
        assert after == {**before, S_LOOP: repo_hash, S_MC: repo_hash}
        assert after[S_UNKNOWN] == before[S_UNKNOWN] and after[S_REPO] == before[S_REPO] == repo_hash
        assert [r[0] for r in store._conn.execute("SELECT seq FROM events ORDER BY seq")] == seqs
        again = bf.refold(store, home, salt, dry_run=False, launch=launch)
        assert again["to_refold"] == 0 and store.rewrite_gen() == gen + 1
        # a later refold without the fold (another LOCALAPPDATA) never moves a launch repo's rows back...
        kept = bf.refold(store, home, salt, dry_run=True, keep=frozenset({repo_hash}))
        assert kept["to_refold"] == 0 and kept["kept_launch"] == 2
        # ...which it would without the guard
        assert bf.refold(store, home, salt, dry_run=True)["to_refold"] == 2


def test_a_repo_removed_since_keeps_its_folded_rows_through_its_stored_launches(tmp_path, capsys):
    from tools import demo_agents as da
    folder, env = store_folder(tmp_path)
    wt_root = str(launcher.default_worktrees_root(env))
    salt = Salt.load_or_create(folder)
    home = wt_tree(tmp_path / "claude", wt_root)
    path = folder / "events.sqlite3"
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    adapter = ClaudeTranscriptAdapter(home, salt)
    adapter.launch_fold, _ = fold(root=wt_root)  # the live 1.6.0 collector folded them
    with Store(path, salt) as store:
        ingest_once(adapter, store, force_flush=True)
        folded = labels(store)
        assert folded[S_LOOP] == folded[S_MC] == repo_hash
        assert bf.launch_keep(store, folder, salt) == frozenset()  # no repo listed, nothing launched
        store.append([da.launched(1, "2026-11-20T10:00:00.000Z", "0110dce9-0000-4000-8000-000000000000",
                                  project=repo_hash)])
        assert bf.launch_keep(store, folder, salt) == {repo_hash}
    save_repos(folder)  # the repo removed from the launch list after its worktrees were folded
    argv = ["--refold", "--store", str(path), "--claude-dir", str(home), "--antigravity-dir", str(tmp_path / "none")]
    assert bf.main(argv, env=env) == 0
    out = capsys.readouterr().out
    assert "to_refold=0" in out and "kept_launch=2" in out
    with Store(path, salt) as store:
        assert labels(store) == folded
        moved = B.join(["C:", "synthetic", "Repo Moved"])
    save_repos(folder, launcher.Repo("h:" + "e" * 16, moved, "Moved"))
    with Store(path, salt) as store:  # a listed repo counts by its folder's project hash (never by its id)
        assert bf.launch_keep(store, folder, salt) == {repo_hash, projects.project_hash_of(moved, salt.hash)}


def test_a_repo_used_only_for_loops_keeps_its_folded_rows_after_removal(tmp_path, capsys):
    # second review R-P-1: a loop run emits no run.launched, only a launcher-sourced run.started with the repo's hash
    from tools import demo_agents as da
    folder, env = store_folder(tmp_path)
    wt_root = str(launcher.default_worktrees_root(env))
    salt = Salt.load_or_create(folder)
    home = wt_tree(tmp_path / "claude", wt_root)
    path = folder / "events.sqlite3"
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    adapter = ClaudeTranscriptAdapter(home, salt)
    adapter.launch_fold, _ = fold(root=wt_root)
    loop_run = schema.make_run_id("script", "loop-db059a51")
    with Store(path, salt) as store:
        ingest_once(adapter, store, force_flush=True)
        folded = labels(store)
        ts = "2026-11-20T10:00:00.000Z"
        store.append([da._script_event("run.started", loop_run, ts, "loop:db059a51:run.started",
                                       {"script_name": "loop synthetic", "project_label": repo_hash},
                                       source=launcher.SOURCE_KIND, auth="internal")])
        assert bf.launch_keep(store, folder, salt) == {repo_hash}
        other = "h:" + "c" * 16  # a script run from another source names no launch repo
        store.append([da._script_event("run.started", schema.make_run_id("script", "client"), ts, "client:1",
                                       {"script_name": "client", "project_label": other})])
        assert bf.launch_keep(store, folder, salt) == {repo_hash}
    argv = ["--refold", "--store", str(path), "--claude-dir", str(home), "--antigravity-dir", str(tmp_path / "none")]
    assert bf.main(argv, env=env) == 0  # no launch settings at all: the repo is not listed
    out = capsys.readouterr().out
    assert "to_refold=0" in out and "kept_launch=2" in out
    with Store(path, salt) as store:
        assert labels(store) == folded


def test_the_refold_tool_takes_the_root_from_the_env_and_the_repos_from_the_store_folder(tmp_path, capsys):
    folder, env = store_folder(tmp_path)
    wt_root = str(launcher.default_worktrees_root(env))
    salt = Salt.load_or_create(folder)
    home = wt_tree(tmp_path / "claude", wt_root)
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        before = labels(store)
    save_repos(folder, launcher.Repo(RID, REPO, "Repo One"))
    argv = ["--refold", "--store", str(path), "--claude-dir", str(home), "--antigravity-dir", str(tmp_path / "none")]
    assert bf.main([*argv, "--dry-run"], env=env) == 0
    out = capsys.readouterr().out
    assert out.startswith("dry run: ") and "to_refold=2" in out and "refolded=0" in out
    with Store(path, salt) as store:
        assert labels(store) == before
    assert bf.main(argv, env=env) == 0
    assert "refolded=2" in capsys.readouterr().out
    repo_hash = projects.project_hash_of(REPO, salt.hash)
    with Store(path, salt) as store:
        assert labels(store) == {**before, S_LOOP: repo_hash, S_MC: repo_hash}
    other = {"LOCALAPPDATA": str(tmp_path / "elsewhere")}  # another root: the folded rows are kept, never moved back
    assert bf.main([*argv, "--dry-run"], env=other) == 0
    out = capsys.readouterr().out
    assert "to_refold=0" in out and "kept_launch=2" in out
    assert bf.main(argv, env=other) == 0
    with Store(path, salt) as store:
        assert labels(store) == {**before, S_LOOP: repo_hash, S_MC: repo_hash}
    assert not any(json.dumps(v) in out for v in (LOOP, MC, wt_root))
