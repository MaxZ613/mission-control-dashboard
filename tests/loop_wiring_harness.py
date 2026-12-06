"""Stage 5.1 C5b test harness: one launcher with its loop wiring over temp repositories (a dashboard repo holding the
committed loop-proposer template, and a loop repo made by tools/new_loop.py from loop-template/), B7's fake Job layer and
B1's real Presence with a fixed test key.

Nothing reaches a real claude: a proposer is never run (the test plays it: it edits harness/ in the sparse worktree the
wiring made, then writes a CLI result into its stdout file); an eval child IS run for real (python -I on the frozen
grader's eval.py from the wiring's export) with the template's fake model (MC_LOOP_FAKE_MODEL=1 under pytest), in a
kill-on-close job (tests/children.py). git is real, on temp repositories only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import children
from core.agents import launcher, loop_runner as lr, loop_wiring
from test_agents_b7 import ALICE, CLI, SALT, Clock, FakeJobs, approve, enrolled_presence, git, make_repo, result
from tools import new_loop

ROOT = Path(__file__).resolve().parent.parent
PROPOSER_JSON = (ROOT / "pipeline-templates" / "loop-proposer.json").read_bytes()
FAKE_MODEL = {"MC_LOOP_FAKE_MODEL": "1", "PYTEST_CURRENT_TEST": "c5b"}
SALT_OF = SALT  # the harness's salt (stores in the route tests)


TEMPLATE_ROOT: Path | None = None  # TS: set once per session (per xdist worker) by tests/conftest.py; None: build each time


def _key_of(files: dict) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        text = files[name]
        digest.update(name.encode() + b"\0" + (text if isinstance(text, bytes) else text.encode()) + b"\0")
    return digest.hexdigest()[:16]


def template_root() -> Path | None:
    """This module's TEMPLATE_ROOT, else the one tests/conftest.py set on the harness under its other name: the module is
    imported as `loop_wiring_harness` by most files and lazily as `tests.loop_wiring_harness` (a second module object)
    inside some tests (test_restart_c2b), after the session fixture ran (fix round finding 4)."""
    if TEMPLATE_ROOT is not None:
        return TEMPLATE_ROOT
    for name in ("loop_wiring_harness", "tests.loop_wiring_harness"):
        module = sys.modules.get(name)
        if name != __name__ and module is not None and getattr(module, "TEMPLATE_ROOT", None) is not None:
            return module.TEMPLATE_ROOT
    return None


def neutral_git_env(home: Path) -> dict:
    """The environment a template is built in: an empty home and no system or global git config, whichever test happens
    to build it first in a worker (some tests point HOME at their own temp folder, some do not), so it is the same repo
    in every worker and every order. Passed to the builder; this process's environment is never changed (fix round
    finding 8)."""
    home.mkdir(exist_ok=True)
    empty = home / "empty-gitconfig"
    empty.write_bytes(b"")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_") and k.upper() != "XDG_CONFIG_HOME"}
    env.update(HOME=str(home), USERPROFILE=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty))
    return env


def from_template(target: Path, key: str, build) -> None:
    """TS (test speed): a fresh repo at `target`, as `build(target, env)` would make it, copied from one built once per
    session. `env` is None when there is no template root (the repo is built in place, as before), else the neutral
    environment the template is built in.

    Every harness used to run `git init`, `add` and `commit` (and tools/new_loop.py's copy) for its two toy repos, about
    2 s a test on this machine. The repos hold no absolute path (no worktree, no remote), so a byte copy of a repo built
    the same way IS that repo: the same files, objects and refs; only the commit dates are those of the first build. Each
    test still gets its own copy under its own tmp_path, never shared, so what a test does to it stays its own."""
    root = template_root()
    if root is None:
        build(target, None)
        return
    cached = root / key
    if not cached.is_dir():
        partial = root / f"{key}.partial"
        if partial.exists():
            shutil.rmtree(partial, onexc=_writable_retry)
        build(partial, neutral_git_env(root / "home"))
        os.replace(partial, cached)  # complete or absent: a build that failed half-way is never copied
    shutil.copytree(cached, target)


def toy_repo(path: Path, files: dict, env: dict | None) -> None:
    """make_repo (test_agents_b7) with an explicit environment when one is given: init, the files, one commit."""
    if env is None:
        make_repo(path, files)
        return
    path.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_bytes(text if isinstance(text, bytes) else text.encode())
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        children.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                      "-c", "core.autocrlf=false", *args], cwd=path, env=env, capture_output=True, check=True, timeout=20)

def _writable_retry(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)  # git's object files are read-only on Windows
    func(path)


class RunJobs(FakeJobs):
    """B7's FakeJobs, except that an eval (argv[0] is the test's python) really runs, to its end, inside spawn."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.eval_runs = 0
        self.outputs: list[tuple] = []  # (exit code, stdout tail, stderr tail) per eval: a failing eval's reason
        self.on_spawn = None  # a test's look at the moment of a spawn (the write-ahead check)
        self.hold_evals = False  # True: an eval is spawned but not run (left "running", as one lost at a restart)
        self.eval_timeout = 60.0  # seconds per eval child (C9: the tests loop's real pytest runs need longer)

    def spawn(self, argv, *, cwd, env, stdout, job, flags, before_resume=None):
        if self.on_spawn is not None:
            self.on_spawn(argv, env)
        spawned = super().spawn(argv, cwd=cwd, env=env, stdout=stdout, job=job, flags=flags, before_resume=before_resume)
        if argv[0] == sys.executable and not self.hold_evals:
            self.eval_runs += 1
            done = children.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=self.eval_timeout)
            self.outputs.append((done.returncode, done.stdout[-1500:], done.stderr[-1500:]))
            p = self.procs[spawned.pid]
            p["alive"], p["proc"].code = False, done.returncode
        return spawned


class LH:
    """The C5b harness. `h.wiring` is the launcher's LoopWiring."""

    def __init__(self, tmp_path: Path, *, max_runs=3, start=True, jobs=None, clock=None, presence=True,
                 loop_files: dict | None = None, extra_templates: dict | None = None, loop_dir: Path | None = None,
                 loop_name: str = "Toy loop", more_repos: tuple = ()):
        """C9: `loop_dir` is an existing loop repo to use instead of tmp_path/"loop" (a clone of a real loop repo), named
        `loop_name` in Settings; `more_repos` adds further launch repos as (path, name) pairs (see repo_id_of)."""
        assert not (loop_files and loop_dir), "loop_files are committed to a new toy loop, not to a given loop_dir"
        self.tmp = tmp_path
        self.dash = tmp_path / "dash"
        if not self.dash.exists():
            files = {"pipeline-templates/loop-proposer.json": PROPOSER_JSON, **(extra_templates or {})}
            from_template(self.dash, "dash-" + _key_of(files), lambda target, env: toy_repo(target, files, env))
        self.loop = loop_dir or tmp_path / "loop"
        if not self.loop.exists():
            from_template(self.loop, "loop", lambda target, _env: new_loop.new_loop(target))  # (its GitRunner: no global config)
            if loop_files:
                commit(self.loop, loop_files)
        self.store_dir = tmp_path / "store"
        self.store_dir.mkdir(exist_ok=True)
        self.settings_path = self.store_dir / launcher.SETTINGS_FILE
        self.repo_id = self.repo_id_of(self.loop)
        if not self.settings_path.exists():
            repos = (launcher.Repo(self.repo_id, str(self.loop), loop_name),
                     *(launcher.Repo(self.repo_id_of(path), str(path), name) for path, name in more_repos))
            launcher.save_settings(self.settings_path, approve(launcher.LaunchSettings(max_runs=max_runs, repos=repos)))
        self.clock = clock or Clock()
        self.jobs = jobs or RunJobs()
        self.events: list[dict] = []
        self.presence = enrolled_presence(tmp_path / "presence", self.clock.mono) if presence else None
        self.mc_dir = tmp_path / "mc"
        self.mc_dir.mkdir(exist_ok=True)
        self.launcher = launcher.Launcher(self.store_dir / launcher.LAUNCH_DIR, settings_path=self.settings_path,
                                          dashboard=self.dash, git=launcher.GitRunner(), jobs=self.jobs,
                                          cli=lambda: CLI, presence=self.presence, emit=self.events.extend,
                                          hash_value=SALT.hash, mc_dir=self.mc_dir, wall=self.clock.wall,
                                          mono=self.clock.mono, start=lambda fn: fn(),
                                          worktrees=tmp_path / "worktrees")
        self.wiring = self.launcher.loops
        self.wiring.python = sys.executable
        self.wiring.has_pytest = lambda _python: True
        self.wiring.child_env_extra = dict(FAKE_MODEL)
        if start:
            self.launcher.start()

    @staticmethod
    def repo_id_of(path: Path) -> str:
        """The launch repo id Settings gives the repo at `path`."""
        return SALT.hash("launch-repo:" + launcher._norm_path(str(path)))

    # --- the routes, as the app calls them ---------------------------------------------------------------------------
    def head(self) -> str:
        return git(self.loop, "rev-parse", "HEAD")

    def body(self, **over) -> dict:
        b = {"repo": self.repo_id, "pin": self.head(), "iterations": 1, "best_of": 1, "cost_cap_usd": 5.0, "plateau": 2,
             "models": {"proposer": "sonnet", "eval": "haiku"}, "privacy": "semi",
             "repeats": 1}  # 5.2 DR: the template starts at 2; a request naming none is tested in test_loop_default_repeats_dr
        b.update(over)
        return b

    @staticmethod
    def sign(item_id: str, nonce: str, summary: str, key=ALICE, purpose: str = launcher.PURPOSE) -> str:
        return key.sign_b64(purpose, launcher.proof_message(item_id, nonce, summary))

    @staticmethod
    def card_sign(item_id: str, nonce: str, summary: str, key=ALICE) -> str:
        """5.2 D3: a card's decision is signed under its own purpose (mc-card-v1), never a launch's."""
        return key.sign_b64(loop_wiring.CARD_PURPOSE, launcher.proof_message(item_id, nonce, summary))

    def start_loop(self, **over) -> str:
        prepared = self.wiring.prepare(self.body(**over))
        done = self.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                                   "signature": self.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
        return done["run_id"]

    def run(self, run_id) -> "loop_wiring.LoopRun":
        return self.wiring.runs[run_id]

    def decide(self, run_id, approve_it=True, key=ALICE) -> dict:
        card = self.wiring.detail({"run_id": run_id})["card"]
        prepared = self.wiring.card_prepare({"run_id": run_id, "card_id": card["id"],
                                             "decision": "approve" if approve_it else "turn_down"})
        return self.wiring.card_commit({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"],
                                        "signature": self.sign(prepared["prepare_id"], prepared["nonce"],
                                                               prepared["summary"], key, loop_wiring.CARD_PURPOSE)})

    def promote(self, action, target=None, key=ALICE, privacy="semi", repo=None) -> dict:
        """5.2 D3: prepare and commit one promotion (go_live, revert, shadow) for `target` (a version id; default: the
        first offered candidate for a go-live or shadow, the first offered revert for a revert), signed under the
        purpose the prepare names."""
        repo = repo or self.repo_id
        if target is None:
            view = self.wiring.promotion_view(repo, privacy)
            rows = view["reverts"] if action == "revert" else view["candidates"]
            assert rows, f"nothing offered for {action}: {view}"
            target = rows[0]["id"]
        prepared = self.prepare_promotion(action, target, privacy, repo)
        return self.wiring.promote_commit({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"],
                                           "signature": self.sign(prepared["prepare_id"], prepared["nonce"],
                                                                  prepared["summary"], key, prepared["purpose"])})

    def prepare_promotion(self, action, target, privacy="semi", repo=None) -> dict:
        return self.wiring.promote_prepare({"repo": repo or self.repo_id, "action": action, "target": target,
                                            "privacy": privacy})

    def go_live(self, target=None, key=ALICE, privacy="semi") -> dict:
        return self.promote("go_live", target, key, privacy)

    def settle(self, run_id) -> None:
        """Stop the run (if it still runs) and tick until it has stopped and owes no child: a promotion needs it."""
        if not self.run(run_id).stopped():
            self.wiring.stop({"run_id": run_id})
        self.drive(run_id, until=lambda: self.run(run_id).stopped() and not self.run(run_id).busy())

    def approve_and_go_live(self, run_id, key=ALICE) -> dict:
        """The 5.1 meaning of an approval, in 5.2 D3's two steps: approve the card, stop the run, make it live."""
        self.decide(run_id, key=key)
        self.settle(run_id)
        return self.go_live(key=key)

    def record_entry(self, commit: str, tree_hash: str | None, state: str = "approved", repo=None) -> str:
        """5.2 D3: one entry written straight into the repo's record (never active). Its id."""
        return self._record(commit, tree_hash, state, live=False, repo=repo)

    def record_live(self, commit: str, tree_hash: str | None, repo=None) -> str:
        """5.2 D3: an active version written straight into the repo's record (its entry, then a go-live line), as a
        signed go-live leaves it, for tests that need one without running a loop. The ref is not touched. Its id."""
        return self._record(commit, tree_hash, "approved", live=True, repo=repo)

    def _record(self, commit: str, tree_hash: str | None, state: str, *, live: bool, repo=None) -> str:
        from core.agents import lineage
        repo = repo or self.repo_id
        w, vid, now = self.wiring, lineage.version_id(commit, tree_hash), self.clock.wall()
        with w._lineage_mu:
            store = w._lineage_store(repo)
            assert store is not None
            events = [] if vid in store.entries else [("entry.created", now, {
                "id": vid, "commit": commit, "tree_hash": tree_hash, "rules_id": tree_hash, "made_from": None,
                "parent_id": None, "source": "run", "state": state, "decision": "user", "was_active": False,
                "edit": None, "first_seen": now})]
            if live:
                events.append(("promotion", now, {"action": "go_live", "id": vid, "active": store.active,
                                                  "purpose": "mc-golive-v1", "shadow": None}))
            raw, seq, last = lineage.to_append(store, events)
            w._lineage_append(w._lineage_path(repo), raw)
            lineage.advance(store, events, seq, last)
            w._lineage_head(repo, store)
        return vid

    # --- driving ----------------------------------------------------------------------------------------------------
    def drive(self, run_id, propose=None, until=None, ticks=200):
        """Tick until `until()` (default: a card waits or the loop stopped). Each new proposer spawn is played by
        `propose(h, spawned)` (default: add a sub rule, which the fake model then gets right)."""
        propose = propose or add_rule("sub", "mul")
        until = until or (lambda: self.run(run_id).runner.pending_card() is not None or self.run(run_id).stopped())
        seen = {s["pid"] for s in self.jobs.spawned if s["argv"][0] != str(CLI[0])}
        for _ in range(ticks):
            for s in list(self.jobs.spawned):
                if s["pid"] in seen:
                    continue
                seen.add(s["pid"])
                if s["argv"][0] == str(CLI[0]) and self.jobs.procs[s["pid"]]["alive"]:
                    propose(self, s)
            if until():
                return
            self.clock.advance(1)
            self.wiring.tick()
        raise AssertionError(f"the loop did not get there in {ticks} ticks: {self.run(run_id).runner.s['phase']}")

    def types(self):
        return [e["type"] for e in self.events]


def commit(path: Path, files: dict, message: str = "c") -> str:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")


def small_unseen(loop: Path, n: int = 4) -> str:
    """5.2 FB: keep only the toy loop's first `n` unseen questions (loop.json's holdout count set to `n`, the other
    question files removed), committed on top of a test's own copy. The template had 4 until 5.2 SX made it 12; a test
    whose point needs a small unseen set (a cap of `n` looks, a warning at half of it) builds on this instead of on
    whatever the template holds. The new HEAD."""
    spec = json.loads((loop / "loop.json").read_text(encoding="utf-8"))
    questions = sorted((loop / "immutable" / "holdout").glob("q*.json"))
    assert len(questions) == spec["splits"]["holdout"] >= n, "the toy loop's unseen files and count disagree"
    for path in questions[n:]:
        path.unlink()  # (commit's `git add -A` records the removal)
    spec["splits"]["holdout"] = n
    return commit(loop, {"loop.json": json.dumps(spec, indent=2) + "\n"}, f"{n} unseen questions")


def small_unseen_harness(make, tmp_path: Path, n: int = 4, **kw) -> "LH":
    """5.2 FB: `make(tmp_path, **kw)` (LH, or a fixture's harness builder such as d5_harness or d6_harness) on a toy loop
    with `n` unseen questions (small_unseen), committed before the launcher starts."""
    h = make(tmp_path, start=False, **kw)
    small_unseen(h.loop, n)
    h.launcher.start()
    return h


def add_rule(*ops: str, cost=0.05, extra: dict | None = None):
    """A proposer that adds harness/skills/<ops>-<pid>.md with a `rule: <op>` line per op (rung 5A: add-only), then ends
    successfully. The fake model then gets those operations right (sub and mul: every unseen question)."""
    def play(h: LH, spawned: dict) -> None:
        wt = Path(spawned["cwd"])
        skill = wt / "harness" / "skills" / f"{'-'.join(ops)}-{spawned['pid']}.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text("".join(f"rule: {op}\n" for op in ops), encoding="utf-8")
        for name, text in (extra or {}).items():
            (wt / name).parent.mkdir(parents=True, exist_ok=True)
            (wt / name).write_text(text, encoding="utf-8")
        h.jobs.finish(spawned["pid"], result(session_id=None, total_cost_usd=cost))
    return play


def crash_proposer(h: LH, spawned: dict) -> None:
    h.jobs.finish(spawned["pid"], result(is_error=True, subtype="error_during_execution", total_cost_usd=0.01))


def idle_proposer(h: LH, spawned: dict) -> None:  # leaves it running
    return None


def events_of(h: LH, etype: str) -> list[dict]:
    return [e for e in h.events if e["type"] == etype]


def state_doc(h: LH) -> dict:
    return json.loads((h.store_dir / launcher.LAUNCH_DIR / launcher.STATE_FILE).read_text(encoding="utf-8"))


__all__ = ["SALT_OF", "LH", "RunJobs", "add_rule", "crash_proposer", "idle_proposer", "events_of", "state_doc", "commit", "lr",
           "ALICE", "CLI", "Clock", "FakeJobs", "result", "git", "small_unseen", "small_unseen_harness"]
