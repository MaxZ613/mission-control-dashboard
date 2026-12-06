"""Synthetic agents data for the demo server and the A3 tests: event builders and a demo store. No real file is read.

Every value is invented. The demo store holds a few live runs (one waiting for approval, one waiting for input, a
subagent folded under its parent, an Antigravity run), one failed run, and usage spread over the last days, so every
widget state has something to show. `DEMO_PRIVATE` lists the project names and titles a privacy mask must hide.

A3b: projects are salted hashes as the adapters store them (DEMO_HASHES), named at read time by the demo's settings
(DEMO_LABELS; one project is left unnamed, so it shows as "#" + 6 hex); a side session shares its project's hash (the
worktree fold); titles (synthetic) come from the desktop index (run.info) and the Antigravity DB (run.title); two runs
have been idle for longer than STALE_IDLE_S, for the "older idle" line.

A3c (Settings -> Projects): a3c_events adds ended runs of three more unnamed projects, one active hours ago and two last
active more than 14 days ago (the "older" fold), plus two hidden ones (DEMO_HIDDEN, hidden in the demo settings); the
stand-in collector's folder-name suggestions (DEMO_SUGGESTIONS, synthetic, held in memory like the real collector's) name
two of them. demo_events is unchanged (the API tests count its runs); the demo store holds both.
"""

from __future__ import annotations

import os
import secrets
import sys
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import schema  # noqa: E402
from core.agents.salt import Salt  # noqa: E402
from core.agents.store import Store, to_ts  # noqa: E402

DEMO_PROJECTS = ("DemoProject Orion", "DemoProject Vega", "DemoProject Lyra")
DEMO_HASHES = ("h:a1b2c3d4e5f60001", "h:b2c3d4e5f6a70002", "h:c3d4e5f6a7b80003")  # stand-ins for salted project hashes
DEMO_UNNAMED = "h:9f8e7d6c5b4a3921"  # a project nobody named: shown as "#9f8e7d"
DEMO_LABELS = dict(zip(DEMO_HASHES, DEMO_PROJECTS))
DEMO_TITLES = ("Refactor the demo parser", "Draw the demo star map", "Demo side quest")  # synthetic titles
# A3c: unnamed projects for the Settings list: one recent, two older than 14 days, two hidden
DEMO_RECENT = "h:d4e5f6a7b8c90004"
DEMO_OLD = ("h:e5f6a7b8c9d00005", "h:f6a7b8c9d0e10006")
DEMO_HIDDEN = ("h:0a1b2c3d4e5f0007", "h:1b2c3d4e5f600008")
DEMO_SUGGESTIONS = {DEMO_RECENT: "Demo Atlas", DEMO_OLD[0]: "demo-archive"}  # what the stand-in collector suggests
DEMO_PRIVATE = DEMO_PROJECTS + DEMO_TITLES + tuple(DEMO_SUGGESTIONS.values())  # what the UI would show, masked from semi up
ADAPTER = "1.0.0"


def run_id(kind: str, n: int, agent: str | None = None) -> str:
    return schema.make_run_id(kind, f"{n:08x}-0000-4000-8000-{n:012x}", agent)


def _event(etype, *, kind, key, ts, run, data, source, parent=None, root=None, link=None):
    return schema.build_event(etype, agent_kind=kind, native_key=key, ts=ts, observed_ts=ts, run_id=run, data=data,
                              source_kind=source, adapter_version=ADAPTER, parent_run_id=parent,
                              root_run_id=root or parent or run, link=link,
                              content_level=schema.TITLE_LEVEL if data.get("title") else "none")


def started(run, ts, *, kind="claude-code", model="claude-sonnet-5-5", project=None, parent=None, link=None, extra=None):
    data = {"model": model} if model else {}  # Antigravity's run.started carries no model (A6)
    data.update(extra or {})  # e.g. Antigravity's subagent_type and model_tier
    if project:
        data["project_label"] = project if project.startswith(("h:", "l:")) else "l:" + project
    return _event("run.started", kind=kind, key=run, ts=ts, run=run, data=data,
                  source="antigravity.transcript" if kind == "antigravity" else "claude.transcript", parent=parent,
                  link=link)


def status(run, ts, value, waiting=None, *, kind="claude-code"):
    key = f"{run}:{ts}:{value}:{waiting or ''}".replace(" ", "_")
    data = {"status": value}
    if waiting:
        data["waiting_for"] = waiting
    return _event("run.status", kind=kind, key=key, ts=ts, run=run, data=data, source="claude.registry")


def ended(run, ts, outcome="unknown", *, kind="claude-code", parent=None):
    return _event("run.ended", kind=kind, key=f"{run}:{ts}", ts=ts, run=run, data={"outcome": outcome},
                  source="claude.transcript", parent=parent, link="subagent" if parent else None)


def usage(run, ts, n, *, kind="claude-code", model="claude-sonnet-5-5", tokens=(100, 50, 1000, 200), parent=None,
          billing="subscription", images=None):
    data = {"model": model, "input": tokens[0], "output": tokens[1], "cache_read": tokens[2], "cache_write": tokens[3],
            "cost_basis": "unknown", "billing": billing}
    if images is not None:  # A8: an image usage event (Antigravity's generate_image)
        data["images"] = images
    return _event("usage", kind=kind, key=f"msg-{run}-{n}", ts=ts, run=run, data=data, source="claude.transcript",
                  parent=parent, link="subagent" if parent else None)


def turn_ended(run, ts, *, kind="claude-code"):
    return _event("turn.ended", kind=kind, key=f"te-{run}-{ts}", ts=ts, run=run, data={"stop_reason": "end_turn"},
                  source="claude.transcript")


def info(run, ts, desktop_id, *, kind="claude-code", title=None):
    data = {"desktop_id": desktop_id}
    if title:
        data["title"] = title
    return _event("run.info", kind=kind, key=f"{run}:{ts}", ts=ts, run=run, data=data, source="claude.desktop-index")


def title_event(run, ts, title, *, kind="antigravity", source="antigravity-db"):
    """A3b: a run.title (the Antigravity DB's, or a transcript rename's)."""
    return _event("run.title", kind=kind, key=f"{run}:{source}:{ts}", ts=ts, run=run,
                  data={"title": title, "title_source": source},
                  source="antigravity.summaries" if kind == "antigravity" else "claude.transcript")


def demo_desktop_id(n: int) -> str:
    return f"local_{n:08x}-0000-4000-8000-{n:012x}"


def demo_events(now: datetime) -> list[dict]:
    """The demo store's events, relative to `now` (UTC)."""
    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    main, sub, waiting, ask, gemini, failed = (run_id("claude-code", 1), run_id("claude-code", 1, "agent01"),
                                               run_id("claude-code", 2), run_id("claude-code", 3),
                                               run_id("antigravity", 4), run_id("claude-code", 5))
    images = run_id("antigravity", 4, "images01")  # an image-generator subagent of the Antigravity conversation
    side, old_idle, old_ag = run_id("claude-code", 6), run_id("claude-code", 7), run_id("antigravity", 8)
    events = [
        started(main, at(hours=2), project=DEMO_HASHES[0], model="claude-opus-5-5"),
        info(main, at(hours=2), demo_desktop_id(1), title=DEMO_TITLES[0]),
        status(main, at(minutes=12), "working"),
        started(sub, at(minutes=9), project=None, parent=main, link="subagent", model="claude-haiku-5-5",
                extra={"agent_type": "Explore"}),  # hand checks: named by its agent type (titles off)
        started(waiting, at(hours=1), project=DEMO_HASHES[1]),
        info(waiting, at(hours=1), demo_desktop_id(2)),
        status(waiting, at(minutes=30), "working"),
        status(waiting, at(minutes=4), "waiting_approval", "permission prompt"),
        started(ask, at(minutes=50), project=DEMO_HASHES[2]),
        status(ask, at(minutes=7), "waiting_input", "input needed"),
        started(gemini, at(minutes=40), kind="antigravity", model=None, project=DEMO_HASHES[0]),
        title_event(gemini, at(minutes=39), DEMO_TITLES[1]),
        status(gemini, at(minutes=3), "idle", kind="antigravity"),
        started(images, at(minutes=20), kind="antigravity", model=None, parent=gemini, link="subagent",
                extra={"subagent_type": "image-generator", "model_tier": "flash"}),
        status(images, at(minutes=2), "idle", kind="antigravity"),
        started(failed, at(hours=3), project=DEMO_HASHES[1]),
        status(failed, at(hours=3), "working"),
        ended(failed, at(minutes=25), "fail"),
        # a side session in a worktree of the first project: the same (folded) project hash
        started(side, at(minutes=30), project=DEMO_HASHES[0], model="claude-sonnet-5-5"),
        info(side, at(minutes=30), demo_desktop_id(6), title=DEMO_TITLES[2]),
        status(side, at(minutes=1), "working"),
        # older than STALE_IDLE_S: off the live list, counted on the "older idle" line
        started(old_idle, at(hours=11), project=DEMO_HASHES[1]),
        status(old_idle, at(hours=9), "idle"),
        started(old_ag, at(hours=31), kind="antigravity", model=None, project=DEMO_UNNAMED),
        status(old_ag, at(hours=30), "idle", kind="antigravity"),
    ]
    n = 0
    recent = {main: (55, 40, 30, 20, 12, 6), sub: (8, 6, 4, 3, 1.5, 0.5), waiting: (50, 42, 35, 31, 30.5, 30.2),
              gemini: (35, 25, 15, 10, 5, 3.5), images: (18, 12, 6)}
    # Antigravity usage is stored with model "other" (no allowed file states it): priced at read time by A6's assumed
    # or tier-mapped model, so the demo shows those labels
    parents = {sub: main, images: gemini}
    for run, kind, model in ((main, "claude-code", "claude-opus-5-5"), (sub, "claude-code", "claude-haiku-5-5"),
                             (waiting, "claude-code", "claude-sonnet-5-5"), (gemini, "antigravity", "other"),
                             (images, "antigravity", "other")):
        for minutes in recent[run]:
            n += 1
            tokens = (2000, 600, 20000, 0) if kind == "antigravity" else (100, 50, 1000, 200)
            events.append(usage(run, at(minutes=minutes), n, kind=kind, model=model, tokens=tokens,
                                billing="api" if kind == "antigravity" else "subscription", parent=parents.get(run)))
    for minutes in (17, 11):  # A8: two billed images (generate_image) of the image-generator subagent, $0.04 each
        n += 1
        events.append(usage(images, at(minutes=minutes), n, kind="antigravity", model="imagen-3.0-generate-002",
                            tokens=(0, 0, 0, 0), billing="api", parent=gemini, images=1))
    for day in range(1, 6):  # history over the week: two requests a day
        for i in range(2):
            n += 1
            events.append(usage(main, at(days=day, hours=i), n, model="claude-sonnet-5-5", tokens=(400, 300, 5000, 800)))
    events.sort(key=lambda e: e["ts"])
    return events


def a3c_events(now: datetime) -> list[dict]:
    """A3c: ended runs of the projects the Settings list folds or hides (no usage, never live): a recent one, two last
    active 20 and 40 days ago, and the two hidden ones (an Antigravity run among them, for the agent kinds line)."""
    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    rows = ((10, "claude-code", DEMO_RECENT, {"hours": 5}), (11, "antigravity", DEMO_RECENT, {"hours": 4}),
            (12, "claude-code", DEMO_OLD[0], {"days": 20}), (13, "claude-code", DEMO_OLD[1], {"days": 40}),
            (14, "claude-code", DEMO_HIDDEN[0], {"days": 2}), (15, "antigravity", DEMO_HIDDEN[1], {"days": 30}))
    events = []
    for n, kind, project, ago in rows:
        run = run_id(kind, n)
        start = now - timedelta(**ago)
        events += [started(run, to_ts(start - timedelta(hours=1)), kind=kind, project=project,
                           model=None if kind == "antigravity" else "claude-sonnet-5-5"),
                   ended(run, to_ts(start), "success", kind=kind)]
    return sorted(events, key=lambda e: e["ts"])


# --- B6a: what the Agents page's run detail shows (tools, permission decisions, a status history) --------------------------
DEMO_MCP_TOOL = "h:7e57ab1e00c0ffee"  # a stand-in for the salted hash of a tool the adapter would not name


def tool_started(run, ts, tool, use, *, kind="claude-code", parent=None):
    return _event("tool.started", kind=kind, key=use, ts=ts, run=run, data={"tool_use_id": use, "tool": tool},
                  source="claude.transcript", parent=parent, link="subagent" if parent else None)


def tool_ended(run, ts, use, ok=True, *, error_kind=None, kind="claude-code", parent=None):
    data = {"tool_use_id": use, "ok": ok}
    if error_kind:
        data["error_kind"] = error_kind
    return _event("tool.ended", kind=kind, key=use, ts=ts, run=run, data=data, source="claude.transcript",
                  parent=parent, link="subagent" if parent else None)


def decided(run, ts, decision, source, *, kind="claude-code"):
    return _event("approval.decided", kind=kind, key=f"ad-{run}-{ts}", ts=ts, run=run,
                  data={"decision": decision, "source": source}, source="claude.transcript")


def b6a_events(now: datetime) -> list[dict]:
    """B6a: the first run's tools (one failing Edit, one failing Bash, a hashed tool), its subagent's tools, an earlier
    status history, and the waiting run's permission decisions (allowed by the classifier and a rule, one denied by the
    user, one tool call denied). All before each run's newest activity, so the board shows the same states as without
    them. The CLI run (no run.info, so no desktop_id) and the Antigravity run are demo_events' own."""
    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    main, sub, waiting = run_id("claude-code", 1), run_id("claude-code", 1, "agent01"), run_id("claude-code", 2)
    events = [status(main, at(minutes=90), "working"), status(main, at(minutes=70), "waiting_approval", "permission prompt"),
              status(main, at(minutes=68), "working"), status(main, at(minutes=40), "idle")]
    plan = ((main, "Read", 6, None), (main, "Edit", 3, "failed"), (main, "Bash", 4, "failed"), (main, DEMO_MCP_TOOL, 2, None),
            (sub, "Grep", 3, None), (sub, "Read", 2, None), (waiting, "Bash", 3, "denied"), (waiting, "Write", 1, None))
    n = 0
    for run, tool, calls, failure in plan:
        parent = main if run == sub else None
        for i in range(calls):
            n += 1
            use = f"toolu_demo{n:04d}"
            minute = (55 if run == main else 8 if run == sub else 40) - n * 0.2
            events.append(tool_started(run, at(minutes=minute), tool, use, parent=parent))
            fail = failure is not None and i == 0
            events.append(tool_ended(run, at(minutes=minute - 0.1), use, not fail,
                                     error_kind=failure if fail else None, parent=parent))
    for minutes, decision, source in ((38, "allow", "classifier"), (36, "allow", "classifier"), (34, "allow", "rule"),
                                      (33, "deny", "user"), (31, "allow", "classifier")):
        events.append(decided(waiting, at(minutes=minutes), decision, source))
    return sorted(events, key=lambda e: e["ts"])


# --- B6b: the run tree and the pipeline flow strip (docs/briefs/s4-b6b-tree.md) --------------------------------------------
# A family four deep whose root has ended (its live children keep it under Running now, dimmed), a side session in it,
# and one whole pipeline seeded as STORE events (Draft 2 item 9, never through the demo launcher): implementer -> second
# review (changes) -> fix round 1 (resumes the implementer, follows the review) -> second review round 1 (still running).
# Every live run here is idle (one observation, no turn end): never stuck, never "your turn", never in Needs you, so the
# other specs' counts ("Needs you has 3 items", "2 older idle") are unchanged.
B6B_TEMPLATE_VERSION = "b6" * 32
B6B_PIPELINE = "b6b00000-0000-4000-8000-0000000000f1"
B6B_LAUNCHES = tuple(f"b6b0000{i}-0000-4000-8000-00000000000{i}" for i in range(1, 5))  # implementer, review, fix, review
B6B_FAMILY = (0x20, 0x21, 0x22, 0x23)  # root (ended), subagent, its subagent, and one more level
B6B_SIDE = 0x24  # a side session of the family's root
B6B_STEPS = (0x25, 0x26, 0x27, 0x28)  # the pipeline steps' sessions (one run each)


def demo_session(n: int) -> str:
    """The session id whose run is run_id("claude-code", n) (the launcher names a launch's run by its session)."""
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def _launch_event(etype, run, ts, native, data):
    return schema.build_event(etype, agent_kind="claude-code", native_key=native, ts=ts, observed_ts=ts, run_id=run,
                              data={k: v for k, v in data.items() if v is not None}, source_kind="launcher",
                              adapter_version=ADAPTER, auth="internal")


def launched(n, ts, launch_id, *, step="implementer", pipeline=None, parent_launch=None, resumed_from=None, fix_round=0,
             project=None, template_id=None):
    """A run.launched as the launcher writes it (B7 + B8a fields), on the run of session `n`."""
    return _launch_event("run.launched", run_id("claude-code", n), ts, f"launch:{launch_id}", {
        "launch_id": launch_id, "template_id": template_id or step, "template_version": B6B_TEMPLATE_VERSION,
        "pipeline_id": pipeline, "step": step if pipeline else None, "params": {"slot": 5},
        "base_commit": "0123456789abcdef0123" "456789abcdef01234567", "repo": "h:7a6b5c4d3e2f1a0b",
        "permission_mode": "acceptEdits", "limits": {"wall_s": 1800, "max_runs": 3}, "session_id": demo_session(n),
        "may_run_commands": False, "resumed_from_launch": resumed_from, "fix_round": fix_round,
        "parent_launch": parent_launch, "project": project})


def launch_ended(n, ts, launch_id, *, outcome="success", end_reason="completed", duration_ms=None):
    return _launch_event("launch.ended", run_id("claude-code", n), ts, f"launch:{launch_id}:ended",
                         {"launch_id": launch_id, "outcome": outcome, "end_reason": end_reason,
                          "duration_ms": duration_ms, "num_turns": 4})


def verdict_event(n, ts, launch_id, verdict="changes"):
    return _launch_event("review.verdict", run_id("claude-code", n), ts, f"launch:{launch_id}:verdict",
                         {"launch_id": launch_id, "verdict": verdict, "findings": {"high": 0, "medium": 2, "low": 1},
                          "claimed_by": "agent"})


def fix_event(n, ts, launch_id, fixed=2, skipped=1):
    return _launch_event("fix.reported", run_id("claude-code", n), ts, f"launch:{launch_id}:fix",
                         {"launch_id": launch_id, "status": "reported", "fixed": fixed, "skipped": skipped,
                          "claimed_by": "agent"})


def b6b_events(now: datetime) -> list[dict]:
    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    root, sub, sub2, sub3 = (run_id("claude-code", n) for n in B6B_FAMILY)
    side = run_id("claude-code", B6B_SIDE)
    events = [
        started(root, at(minutes=70), project=DEMO_HASHES[2]),
        status(root, at(minutes=60), "working"),
        ended(root, at(minutes=15), "success"),
        started(sub, at(minutes=40), parent=root, link="subagent", extra={"agent_type": "Plan"}),
        status(sub, at(minutes=5), "idle"),
        started(sub2, at(minutes=35), parent=sub, link="subagent", extra={"agent_type": "general-purpose"}),
        status(sub2, at(minutes=4), "idle"),
        started(sub3, at(minutes=30), parent=sub2, link="subagent", extra={"agent_type": "claude-code-guide"}),
        status(sub3, at(minutes=3), "idle"),
        started(side, at(minutes=25), project=DEMO_HASHES[2], parent=root, link="side-session"),
        status(side, at(minutes=6), "idle"),
    ]
    impl, review, fix, review2 = B6B_LAUNCHES
    p = B6B_PIPELINE
    s1, s2, s3, s4 = B6B_STEPS
    # (minutes ago) implementer 100-80, review 78-70 (changes), fix round 68-58 (2 fixed), review round 1 from 56, running
    events += [
        launched(s1, at(minutes=100), impl, pipeline=p, project=DEMO_HASHES[0]),
        started(run_id("claude-code", s1), at(minutes=100), project=DEMO_HASHES[0]),
        ended(run_id("claude-code", s1), at(minutes=80), "success"),
        launch_ended(s1, at(minutes=80), impl, duration_ms=20 * 60_000),
        launched(s2, at(minutes=78), review, step="second-reviewer", pipeline=p, parent_launch=impl,
                 project=DEMO_HASHES[0]),
        started(run_id("claude-code", s2), at(minutes=78), project=DEMO_HASHES[0]),
        ended(run_id("claude-code", s2), at(minutes=70), "success"),
        launch_ended(s2, at(minutes=70), review, duration_ms=8 * 60_000),
        verdict_event(s2, at(minutes=70), review, "changes"),
        launched(s3, at(minutes=68), fix, step="fix-round", pipeline=p, parent_launch=review, resumed_from=impl,
                 fix_round=1, project=DEMO_HASHES[0]),
        started(run_id("claude-code", s3), at(minutes=68), project=DEMO_HASHES[0]),
        ended(run_id("claude-code", s3), at(minutes=58), "success"),
        launch_ended(s3, at(minutes=58), fix, duration_ms=10 * 60_000),
        fix_event(s3, at(minutes=58), fix),
        launched(s4, at(minutes=56), review2, step="second-reviewer", pipeline=p, parent_launch=fix, fix_round=1,
                 project=DEMO_HASHES[0]),
        started(run_id("claude-code", s4), at(minutes=56), project=DEMO_HASHES[0]),
        status(run_id("claude-code", s4), at(minutes=2), "idle"),
    ]
    return sorted(events, key=lambda e: e["ts"])


def all_demo_events(now: datetime) -> list[dict]:
    """What the demo store holds: demo_events plus A3c's, (B6a) the run detail's and (B6b) the tree's."""
    return sorted(demo_events(now) + a3c_events(now) + b6a_events(now) + b6b_events(now), key=lambda e: e["ts"])


def populate_demo_store(path: Path, now: datetime | None = None) -> Path:
    """Write the demo store at `path` (a fresh synthetic SQLite store with a fixed in-memory salt)."""
    now = now or datetime.now(timezone.utc)
    store = Store(path, Salt.fixed())
    try:
        store.append(all_demo_events(now))
    finally:
        store.close()
    return path


def demo_settings():
    """The demo's agents settings: the demo labels (one project unnamed), the titles opt-in ON, so titles show, and (A3c)
    two hidden projects."""
    from core.agents.agents_settings import AgentsSettings
    return AgentsSettings(dict(DEMO_LABELS), True, "file", frozenset(DEMO_HIDDEN))


class DemoCollector:
    """The demo server's stand-in for the collector (no process, no channel): health says "running" with synthetic numbers,
    a wipe really empties the demo store, then refills it after REFILL_S so later e2e specs still have data, and a settings
    change (A3b) is applied by the collector's own rules (agents_settings.apply_change) to settings held in memory (never
    a file), turning titles off purging the demo store's titles through the collector's own purge."""

    REFILL_S = 5.0

    def __init__(self, path: Path, now=None):
        self.path = path
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.wipes = 0
        self.agent_settings = demo_settings()
        self.suggested = dict(DEMO_SUGGESTIONS)
        from core.agents import agents_settings, desk
        # 5.2 CM: the desk's state (no key: pairing is a flag in memory); its file beside the demo store, where the app's
        # view reads it, as it reads the real collector's beside the real store
        self.desk = desk.DeskState(None, Path(path).with_name(agents_settings.SETTINGS_FILE), demo=True)

    def load_settings(self):
        return self.agent_settings

    def settings(self, change: dict):
        from core.agents import agents_settings
        from core.agents.api import CollectorAnswer
        from core.agents.collector import purge_titles
        before = self.agent_settings
        if agents_settings.is_hide_change(change):  # HR: by the collector's own rules, against the demo store's rows
            return self.hide_run(change)
        if agents_settings.is_finish_change(change):  # 5.3 E2b item 7: the collector's own rule, against the demo rows
            from core.agents.collector import finish_run_change
            new = finish_run_change(before, change, self._demo_tracker(), self.now())
            if isinstance(new, tuple):
                return CollectorAnswer("error", new[1], new[0])
            self.agent_settings = new
            return CollectorAnswer("ok", {"ok": True, "titles": new.titles, "labels": len(new.labels),
                                          "hidden": len(new.hidden), "purged": 0,
                                          "finished_runs": len(new.finished_runs)}, 200)
        from core.agents import desk, hello_gate
        pairing = hello_gate.desk_gate_action(change)
        if pairing is not None:  # 5.2 AS: pairing and unpairing need Hello first, checked by the collector's own gate
            refused = hello_gate.refusal_of(self.hello_gate(), pairing, change.get("hello"))
            if refused is not None:
                return CollectorAnswer("error", refused[1], refused[0])
            change = hello_gate.without_proof(change)
        if desk.is_pairing_change(change):  # 5.2 CM: pair or unpair the desk (a flag here: the demo makes no key)
            status, body = desk.pairing_command(self.desk, change)
            return CollectorAnswer("ok" if status == 200 else "error", body, status)
        from core.agents import desk_reply
        if desk_reply.is_app_change(change):  # 5.2 RP: the app's view, tap or cancel of a desk reply (the same code)
            status, body = desk_reply.app_command(DemoDeskHost(self), change)
            return CollectorAnswer("ok" if status == 200 else "error", body, status)
        from core.agents import quiet
        if quiet.is_quiet_change(change):  # 5.2 SN/FO: by the collector's own rules function, against the demo rows
            return self.quiet_change(change)
        try:
            new = agents_settings.apply_change(before, change)
        except agents_settings.HiddenLimit:
            return CollectorAnswer("error", {"error": "too many hidden"}, 400)
        except agents_settings.ShapeError:
            return CollectorAnswer("error", {"error": "invalid request"}, 400)
        except agents_settings.SettingsError:
            return CollectorAnswer("error", {"error": "invalid label"}, 400)
        self.agent_settings = new
        purged = 0
        if before.titles != new.titles:
            store = Store(self.path, Salt.fixed())
            try:
                if not new.titles:
                    purged = purge_titles(store)
                else:  # demo only: the synthetic store is rebuilt, so the demo's titles show again (the real
                    store.wipe()  # collector shows titles collected from then on)
                    store.append(all_demo_events(self.now()))
            finally:
                store.close()
        return CollectorAnswer("ok", {"ok": True, "titles": new.titles, "labels": len(new.labels),
                                      "hidden": len(new.hidden), "purged": purged}, 200)

    def hide_run(self, change: dict):
        """HR: what the real collector's _hide_run_command does, with the live rows read from the demo store (the real
        collector has them in memory) and the marks held in memory."""
        import dataclasses
        from core.agents import agents_settings, hidden_runs, projections
        from core.agents.api import CollectorAnswer
        run, hide = change.get("run_id"), change.get("hidden")
        if not (isinstance(run, str) and schema.UUID_RX.fullmatch(run)) or type(hide) is not bool:
            return CollectorAnswer("error", {"error": "invalid request"}, 400)
        current = self.agent_settings
        if hide:
            now = self.now()
            store = Store(self.path, Salt.fixed())
            try:
                tracker = projections.StatusTracker()
                after = 0
                while batch := store.events(after_seq=after, limit=1000):
                    tracker.feed(event for _seq, event in batch)
                    after = batch[-1][0]
            finally:
                store.close()
            if not tracker.is_open(run):
                return CollectorAnswer("error", {"error": "unknown run"}, 400)
            rows, activity = tracker.snapshot(now, relevant_only=True), tracker._meaningful_activity()
            at = max(to_ts(now), hidden_runs.newest_activity(activity, hidden_runs.subtree(rows, run) | {run}))
            kept = hidden_runs.marks_to_keep(current.hidden_runs, activity, tracker._runs.__contains__)
            new = agents_settings.with_hidden_run(dataclasses.replace(current, hidden_runs=kept), run, at)
        else:
            if not any(mark[0] == run for mark in current.hidden_runs):
                return CollectorAnswer("error", {"error": "unknown run"}, 400)
            new = agents_settings.without_hidden_run(current, run)
        self.agent_settings = new
        return CollectorAnswer("ok", {"ok": True, "titles": new.titles, "labels": len(new.labels),
                                      "hidden": len(new.hidden), "purged": 0,
                                      "hidden_runs": len(new.hidden_runs)}, 200)

    def _demo_tracker(self):
        """The demo store read into a status tracker (the real collector holds one in memory)."""
        from core.agents import projections
        store = Store(self.path, Salt.fixed())
        try:
            tracker = projections.StatusTracker()
            after = 0
            while batch := store.events(after_seq=after, limit=1000):
                tracker.feed(event for _seq, event in batch)
                after = batch[-1][0]
        finally:
            store.close()
        return tracker

    def quiet_change(self, change: dict):
        """5.2 SN/FO: what the real collector's _quiet_command does (quiet.apply_change, the one rules function), with
        the rows read from the demo store and the state held in memory."""
        import dataclasses
        from core.agents import quiet
        from core.agents.api import CollectorAnswer
        now = self.now()
        anchor_of = quiet.anchor_from_rows(self._demo_tracker().snapshot(now, relevant_only=True))
        try:
            new_quiet, outcome = quiet.apply_change(self.agent_settings.quiet, change, now, anchor_of)
        except quiet.UnknownRun:
            return CollectorAnswer("error", {"error": "unknown run"}, 400)
        except quiet.QuietError:
            return CollectorAnswer("error", {"error": "invalid request"}, 400)
        current = self.agent_settings
        self.agent_settings = dataclasses.replace(current, quiet=new_quiet)
        return CollectorAnswer("ok", {"ok": True, "titles": current.titles, "labels": len(current.labels),
                                      "hidden": len(current.hidden), "purged": 0, "result": outcome}, 200)

    def desk_command(self, command: str, source: str = "voice", target="oldest", minutes=None, undo_of=None,
                     expect=None) -> tuple[int, dict]:
        """5.2 CM, demo only: what the desk's signed POST /desk/command does on the real collector (desk.parse_body,
        then desk.run, the same rules), against the demo store's rows and the stand-in's settings in memory."""
        from core.agents import desk
        if not self.desk.paired():  # the real channel refuses an unpaired desk before the route (unsigned, unlogged)
            return 401, {"error": "unauthorized"}
        body = desk.parse_body({"id": "demo-" + secrets.token_hex(6), "command": command, "source": source,
                                "target": target, "minutes": minutes, "undo_of": undo_of, "expect": expect})
        if body is None:
            desk.refuse_unread(self.desk, {"command": command, "source": source}, "bad_request")
            return 400, {"error": "bad request"}
        return desk.run(DemoDeskHost(self), body)

    def desk_reply(self, text, target="oldest-your-turn", expect=None, source: str = "voice") -> tuple[int, dict]:
        """5.2 RP, demo only: the desk's `reply` (desk.parse_body, then desk.run: the same rules) against the demo rows.
        `expect` None: the target's current token (the e2e has no status tool to read it from)."""
        from core.agents import desk, desk_reply
        if not self.desk.paired():
            return 401, {"error": "unauthorized"}
        host = DemoDeskHost(self)
        if expect is None:
            targets, _quiet = desk._targets(host, self.now())
            ready = [t for t in targets or [] if desk_reply.may_reply(t)]
            chosen = ready[0] if target == desk_reply.OLDEST_YOUR_TURN and ready else \
                (targets[target] if isinstance(target, int) and targets and 0 <= target < len(targets) else None)
            expect = chosen.token if chosen is not None else "none"
        body = desk.parse_body({"id": "demo-" + secrets.token_hex(6), "command": "reply", "source": source,
                                "target": target, "minutes": None, "undo_of": None, "expect": expect, "text": text})
        if body is None:
            desk.refuse_unread(self.desk, {"command": "reply", "source": source}, "bad_request")
            return 400, {"error": "bad request"}
        return desk.run(host, body)

    def first_main_ref(self) -> int:
        """5.2 RP, demo only: the ref of the first row a reply may go to (the e2e names it, as the desk must when two
        sessions wait); 0 when there is none."""
        from core.agents import desk, desk_reply
        targets, _quiet = desk._targets(DemoDeskHost(self), self.now())
        ready = [t for t in targets or [] if desk_reply.may_reply(t)]
        return ready[0].ref if ready else 0

    def quiet_expire(self) -> None:
        """Demo only (the SN/FO e2e cannot wait 15 minutes): every snooze and a timed focus run out now."""
        import dataclasses
        from core.agents import quiet
        state = self.agent_settings.quiet
        stamp = quiet.to_ts(self.now())
        focus = state.focus if state.focus is None or state.focus[1] is None else (state.focus[0], stamp)
        expired = quiet.QuietState(tuple((run, at, min(until, stamp)) for run, at, until in state.snoozes), focus,
                                   state.hold_all)
        self.agent_settings = dataclasses.replace(self.agent_settings, quiet=expired)

    def suggestions(self):
        """A3c: the stand-in's folder-name suggestions (synthetic, in memory), as the real collector answers a request
        that says privacy off. Unlike the real collector, the demo wipe keeps them (and the labels): later e2e specs
        still find them after a wipe spec ran."""
        from core.agents.api import CollectorAnswer
        if self.stopped:
            return CollectorAnswer("down")
        return CollectorAnswer("ok", {"ok": True, "suggestions": dict(self.suggested)}, 200)

    stopped = False  # A7: the demo autostart switch can stop and start this stand-in

    def shutdown(self):
        from core.agents.api import CollectorAnswer
        self.stopped = True
        return CollectorAnswer("ok", {"ok": True}, 200)

    def health(self):
        from core.agents.api import CollectorAnswer
        if self.stopped:
            return CollectorAnswer("down")
        return CollectorAnswer("ok", {"ok": True, "uptime_s": 360, "store": {"events": 48, "runs": 6, "max_seq": 48},
                                      "live": {"working": 1, "idle": 1, "waiting_approval": 1, "waiting_input": 1,
                                               "unknown": 0}}, 200)

    def wipe(self, include_salt: bool, hello: dict | None = None):
        import threading
        from core.agents import hello_gate
        from core.agents.api import CollectorAnswer
        # 5.2 AS: as the real collector's /wipe, the Hello answer first (the salt reset is its own approval)
        refused = hello_gate.refusal_of(self.hello_gate(), hello_gate.wipe_action({"include_salt": include_salt}), hello)
        if refused is not None:
            return CollectorAnswer("error", refused[1], refused[0])
        store = Store(self.path, Salt.fixed())
        try:
            before = store.count()
            store.wipe()
        finally:
            store.close()
        self.wipes += 1
        import dataclasses
        from core.agents import agents_settings
        self.agent_settings = dataclasses.replace(agents_settings.without_hidden_runs(self.agent_settings),
                                                  finished_runs=())  # HR: as the real wipe (5.3 E2b: its finished marks)
        timer = threading.Timer(self.REFILL_S, self.refill)
        timer.daemon = True
        timer.start()
        return CollectorAnswer("ok", {"ok": True, "events_before": before}, 200)

    def refill(self) -> None:
        from core.agents.collector import strip_titles
        events = all_demo_events(self.now())
        store = Store(self.path, Salt.fixed())
        try:
            store.append(events if self.agent_settings.titles else strip_titles(events))
        finally:
            store.close()

    # --- A4: e2e controls (demo only, see add_demo_routes) ---------------------------------------------------------------
    raised = 0  # how many late runs demo_raise added since the last reset (their numbers stay unique)

    def demo_raise(self, count: int = 1, value: str = "waiting_approval") -> int:
        """Append `count` new runs that start working and then wait (approval by default), all at `now`: what the e2e uses to
        see an alert appear while the app runs (one run) or a burst (many). Returns how many were added."""
        now = self.now()
        events = []
        for _ in range(max(1, min(int(count), MAX_RAISE))):
            self.raised += 1
            run = run_id("claude-code", LATE_BASE + self.raised)
            ts = to_ts(now)
            events += [started(run, to_ts(now - timedelta(seconds=30)), project=DEMO_HASHES[2]),
                       status(run, to_ts(now - timedelta(seconds=20)), "working"),
                       status(run, ts, value, "permission prompt" if value == "waiting_approval" else "input needed")]
        store = Store(self.path, Salt.fixed())
        try:
            store.append(events)
        finally:
            store.close()
        return len(events) // 3

    # --- B1: the presence routes, answered by the REAL core.agents.presence rules in demo mode (which alone accepts the
    # demo presence key, frontend/src/security/demoPresenceKey.ts), on files in the demo's own temp folder ----------------
    _presence = None

    def presence(self):
        from core.agents import presence
        if self._presence is None:
            folder = Path(self.path).parent / "presence-demo"
            folder.mkdir(exist_ok=True)
            self._presence = presence.Presence(folder, demo=True)
            self._presence.start()
        return self._presence

    def _presence_answer(self, status: int, payload: dict):
        from core.agents.api import CollectorAnswer
        if self.stopped:
            return CollectorAnswer("down")
        return CollectorAnswer("ok" if status == 200 else "error", payload, status)

    def presence_status(self):
        return self._presence_answer(200, {"ok": True, **self.presence().status()})

    def presence_challenge(self, purpose: str, bind: str):
        nonce = self.presence().issue(purpose, bind)
        if nonce is None:
            return self._presence_answer(503, {"error": "busy"})
        return self._presence_answer(200, {"ok": True, "nonce": nonce,
                                           "expires_in_s": int(self.presence().challenges.ttl_s)})

    def presence_enrol(self, body: dict):
        return self._presence_answer(*self.presence().enrol(body["public_key_spki_der_b64"], body.get("tpm_backed"),
                                                            body.get("nonce"), body.get("signature")))

    def presence_remove(self, body: dict):
        from core.agents import presence
        from core.agents.api import CollectorAnswer
        status, payload = presence.remove_with_proof(self.presence(), body)
        if status == 401:  # what the real collector's PRESENCE principal answers (unsigned, so: unverified)
            return CollectorAnswer("unverified", status=401)
        return self._presence_answer(status, payload)

    # --- 5.2 AS: the Hello gate (core/agents/hello_gate.py, the collector's own) over the demo's presence ---------------------
    _gate = None

    def hello_gate(self):
        from core.agents import hello_gate
        presence = self.presence()
        if self._gate is None or self._gate.presence is not presence:  # (a presence reset makes a new one)
            self._gate = hello_gate.HelloGate(presence)
        return self._gate

    def hello_prepare(self, action: str):
        return self._presence_answer(*self.hello_gate().prepare({"action": action}))

    def hello_check(self, action: str, hello: dict):
        return self._presence_answer(*self.hello_gate().check({"action": action, "hello": hello}))

    def presence_reset(self) -> None:
        """e2e clean-up: no key, no alerts (a fresh demo folder)."""
        import shutil
        if self._presence is not None:
            shutil.rmtree(self._presence.folder, ignore_errors=True)
        self._presence = None

    def demo_reset(self) -> None:
        """Back to the demo store as it starts (the e2e's clean-up after demo_raise, so later specs see the usual data)."""
        store = Store(self.path, Salt.fixed())
        try:
            store.wipe()
        finally:
            store.close()
        self.raised = 0
        self.refill()


class DemoDeskHost:
    """5.2 CM: what core.agents.desk.run needs of the collector, from the demo stand-in: its settings in memory, its own
    settings change (the collector's rules: agents_settings and quiet), and the status list's candidates, made by the
    collector's own function (status_route.collector_counts) over the demo store read into a tracker, as the real
    collector's writer makes them at each refresh. No launcher (the demo's open launch requests are not desk targets)."""

    launcher = None

    def __init__(self, collector: DemoCollector, now=None):
        self.collector = collector
        self.desk = collector.desk
        self.now = now or collector.now
        self._counts = None

    @property
    def settings(self):
        return self.collector.agent_settings

    def _settings_command(self, change: dict) -> tuple[int, dict]:
        answer = self.collector.settings(change)
        return (answer.status or 503), (answer.body if isinstance(answer.body, dict) else {})

    def desk_store(self, new, which: str) -> None:
        self.collector.agent_settings = new

    @property
    def status_counts(self):
        if self._counts is None:
            import types
            from core.agents import status_route
            tracker = self.collector._demo_tracker()
            store = Store(self.collector.path, Salt.fixed())
            try:
                shim = types.SimpleNamespace(settings=self.settings, tracker=tracker, store=store, status_facts=None,
                                             status_meta=None, launcher=None)
                now = self.now()
                self._counts = status_route.collector_counts(shim, tracker.snapshot(now, relevant_only=True), now)
            finally:
                store.close()
        return self._counts


LATE_BASE = 0x100  # run numbers of the e2e's late runs (above every demo run's)
MAX_RAISE = 60


# --- 5.2 WU: a warm-up feed for the live board (docs/briefs/s5-2-wu-warmup-flicker.md) ------------------------------------
# A backend that restarts (5.2 CR's restart on new code, or any) reads its store from the start: "loading" for up to the
# server's 30 s cap, then "late" with the half-read board until it reaches the head. The probe (docs/briefs/s5-2-wu-report.md)
# recorded the shape of those half-read boards: an old run shown working (its end not read yet), another, an empty board,
# then real rows in another order with a pill that changes once the read reaches it. The demo replays that shape over its
# own full answer, step by step, so the page and the e2e can watch a warm-up. Shape only; demo server only.
WARMUP_STEPS = 5  # step 0 loading, then four half-read boards; the step after the last is the full answer again


def _phantom(run: dict) -> dict:
    """An old run as a half-read store shows it: working, live, alone (its end and its children not read yet)."""
    return {**run, "status": "working", "pill": "working", "waiting_for": None, "stale": False, "children": []}


def _board_counts(groups: list, older: list) -> dict:
    counts = {"working": 0, "waiting": 0, "idle": 0, "older_idle": len(older)}

    def walk(nodes):
        for n in nodes:
            if not n.get("stale") and n.get("pill") in counts:
                counts[n["pill"]] += 1
            walk(n.get("children", []))
    for g in groups:
        walk(g["runs"])
    return counts


def warmup_answer(real: dict, step: int) -> dict:
    """The live answer a warming backend serves at `step` (0 .. WARMUP_STEPS - 1), from the demo's full answer `real`:
    0 loading (nothing), 1 an older run shown working, 2 a second one beside it (growing), 3 an empty board, 4 the real
    board's first two rows in reverse order, the first one's pill changed. Partial throughout; no tree (the rows come from
    the groups, as from an older server), nothing finished or hidden yet."""
    runs = [r for g in real["groups"] for r in g["runs"]]
    older = list(real["older"])
    if step <= 0:
        groups, rest = [], []
    elif step == 1:
        groups, rest = [_phantom(r) for r in older[:1]], older[1:]
    elif step == 2:
        groups, rest = [_phantom(r) for r in older[:2]], older[2:]
    elif step == 3:
        groups, rest = [], older
    else:
        head = [dict(r) for r in reversed(runs[:2])]
        if head:
            changed = "working" if head[0].get("pill") != "working" else "idle"
            head[0] = {**head[0], "pill": changed, "status": changed, "waiting_for": None}
        groups, rest = head, older
    groups = [{"root_run_id": r["run_id"], "runs": [r]} for r in groups]
    answer = {k: v for k, v in real.items() if k != "tree"}
    answer.update(partial=True, warmup="loading" if step <= 0 else "late", groups=groups, older=rest,
                  counts=_board_counts(groups, rest), finished=[], finished_total=0, hidden=[], hidden_total=0)
    return answer


class WarmupFeed:
    """The demo's warm-up switch for one backend view: off (the real answers) until started, then one step per `advance`
    (the e2e moves it, so a spec decides when the page sees each step), and off again after the last step."""

    def __init__(self):
        self.step: int | None = None
        self._lock = _threading.Lock()  # (the module's threading import, below; this runs after the module loaded)

    def start(self) -> int:
        with self._lock:
            self.step = 0
            return self.step

    def advance(self) -> int | None:
        """The next step, or None once past the last (the real, full answer again)."""
        with self._lock:
            if self.step is not None:
                self.step = self.step + 1 if self.step + 1 < WARMUP_STEPS else None
            return self.step

    def stop(self) -> None:
        with self._lock:
            self.step = None

    def answer(self, real: dict) -> dict:
        step = self.step
        return real if step is None else warmup_answer(real, step)


_WARMUP_FEEDS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # view -> its feed (one per demo app)


def install_warmup_feed(view) -> WarmupFeed:
    """Routes this view's live answers through a warm-up feed (the server's live route calls core.agents.api.live at
    answer time, so the wrapper sees every answer; a view with no feed is answered as before)."""
    from core.agents import api as agents_api
    feed = WarmupFeed()
    _WARMUP_FEEDS[view] = feed
    if not getattr(agents_api.live, "wu_feed", False):
        real_live = agents_api.live

        def live(view, level, *args, **kwargs):
            answer = real_live(view, level, *args, **kwargs)
            feed = _WARMUP_FEEDS.get(view)
            return answer if feed is None else feed.answer(answer)
        live.wu_feed = True
        agents_api.live = live
    return feed


def _notice(view) -> None:
    """Makes the agents change notices fire (they compare the view's swaps, among others), so an open page refetches the
    live answer at once instead of at its next poll. No data changes. (Demo only: the counter means "shadow swaps", and a
    bump also drops the usage answer's cache, which is harmless; under the view's lock, as the refresher's own bump.)"""
    if view is not None:
        with view._lock:
            view.swaps += 1


def add_warmup_routes(app, view) -> None:
    """5.2 WU, demo server only: POST /api/demo/agents/warmup starts the feed (step 0, loading), .../warmup/next moves it
    one step (after the last: the full answer), .../warmup/stop turns it off (the specs' clean-up). An app with no
    agents view (a bare test app) gets none."""
    if view is None:
        return
    feed = install_warmup_feed(view)

    @app.post("/api/demo/agents/warmup", include_in_schema=False)
    def demo_warmup_start():
        step = feed.start()
        _notice(view)
        return {"ok": True, "step": step, "steps": WARMUP_STEPS}

    @app.post("/api/demo/agents/warmup/next", include_in_schema=False)
    def demo_warmup_next():
        step = feed.advance()
        _notice(view)
        return {"ok": True, "step": step, "done": step is None}

    @app.post("/api/demo/agents/warmup/stop", include_in_schema=False)
    def demo_warmup_stop():
        feed.stop()
        _notice(view)
        return {"ok": True}


def add_demo_routes(app, config) -> None:
    """A4, demo server only: POST /api/demo/agents/raise?count=N[&kind=input] adds N late waiting runs, POST
    /api/demo/agents/reset restores the demo store. Added only when the agents config's collector is the demo stand-in, so
    the real server never has them (it never calls this either)."""
    collector = getattr(config, "collector", None)
    if not isinstance(collector, DemoCollector):
        return

    @app.post("/api/demo/agents/raise", include_in_schema=False)
    def demo_raise(count: int = 1, kind: str = "approval"):
        added = collector.demo_raise(count, "waiting_input" if kind == "input" else "waiting_approval")
        return {"ok": True, "added": added}

    @app.post("/api/demo/agents/reset", include_in_schema=False)
    def demo_reset():
        collector.demo_reset()
        return {"ok": True}

    add_b4_routes(app, collector)  # B4
    add_warmup_routes(app, getattr(app.state, "agents_view", None))  # 5.2 WU: the warm-up feed

    @app.post("/api/demo/agents/reset-launches", include_in_schema=False)  # s4-fix2: the launch specs' clean-up
    def demo_reset_launches_route():
        return {"ok": True, "stopped": demo_reset_launches(collector)}

    @app.post("/api/demo/presence/reset", include_in_schema=False)  # B1: the e2e's clean-up (no key, no alerts)
    def demo_presence_reset():
        collector.presence_reset()
        return {"ok": True}

    add_b8c_routes(app, collector)  # B8c: an agent's launch request, as the demo stands it in

    @app.post("/api/demo/agents/plant-launches", include_in_schema=False)  # s4-ui: Launched with many launches
    def demo_plant_launches_route():
        return {"ok": True, "planted": demo_plant_launches(collector)}


def demo_config(directory: Path):
    """The demo server's agents configuration: the demo key (accepted here only), a synthetic store in the demo's temp
    directory, and the stand-in collector."""
    from core.agents.api import DEMO_KEY, AgentsConfig, a6_pricing
    path = populate_demo_store(Path(directory) / "agents-demo.sqlite3")
    collector = DemoCollector(path)
    # the real A6 pricing against the synthetic store; billing.json from the demo folder (absent: the defaults), never
    # the user's own; the agents settings from the stand-in collector's memory (A3b), never the user's file
    return AgentsConfig(DEMO_KEY, path, collector, demo=True, load_agents_settings=collector.load_settings,
                        load_launch_settings=collector.load_launch_settings,  # B7: the demo launcher's file
                        **a6_pricing(billing_path=Path(directory) / "billing.json"))


# --- A7: the autostart switch on the demo server (an in-memory Task Scheduler; nothing is registered) -----------------------
DEMO_SID = "S-1-5-21-1000000001-1000000002-1000000003-1001"  # an invented SID


def demo_autostart(directory: Path, collector: "DemoCollector"):
    """The real core.agents.autostart logic over a MemoryScheduler: a synthetic checkout and interpreter in the demo's temp
    folder, off at start, plus one task left behind by a "moved" checkout (so Repair has something to do). The stand-in
    collector is stopped by disable and started by "Start it now" (the scheduler's /Run)."""
    from core.agents import autostart
    base = Path(directory) / "autostart-demo"
    checkout = base / "Demo Checkout"  # a space, as in the real project path
    (checkout / "core" / "agents").mkdir(parents=True, exist_ok=True)
    (checkout / "core" / "agents" / "collector.py").write_text("# demo stand-in\n", encoding="utf-8")
    (checkout / "core" / "agents" / "restart_helper.py").write_text("# demo stand-in\n", encoding="utf-8")  # C2b
    python = base / "Python" / "pythonw.exe"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"")
    moved = autostart.expected_command(base / "Moved Checkout", python, DEMO_SID)  # that folder does not exist
    scheduler = autostart.MemoryScheduler({autostart.task_name(base / "Moved Checkout"): autostart.task_xml(moved)})

    def on_run(_name):
        collector.stopped = False

    scheduler.on_run = on_run
    scheduler.demo_initial = dict(scheduler.tasks)  # B9a: what reset-autostart puts back (the moved copy's task only)
    return autostart.Autostart(checkout, runner=scheduler, interpreter=python, user_sid=DEMO_SID,
                               health=collector.health, shutdown=collector.shutdown, user_names=lambda _sid: (),
                               sleep=lambda _s: None)


def demo_reset_autostart(auto, collector: "DemoCollector") -> None:
    """B9a (s4-b9 Draft 2 M2): the logon switch back to how demo_autostart built it: off, with only the moved copy's
    task, no planted failures, no recorded calls, and the stand-in collector running. In place, on the same objects:
    server.py captured this Autostart (and its scheduler) when the app was built. Autostart keeps no status cache (it
    asks the scheduler on every call); its only memo is the account's SID and names, which a reset doesn't change."""
    runner = auto.runner
    with auto._lock:  # noqa: SLF001 - one action at a time, as Autostart's own actions
        runner.tasks.clear()
        runner.tasks.update(runner.demo_initial)
        runner.fail.clear()
        runner.calls.clear()
        collector.stopped = False


def add_autostart_reset_route(app, auto, config) -> None:
    """B9a, demo server only: POST /api/demo/agents/reset-autostart (agents-autostart.spec.ts calls it before and after
    its test, so --repeat-each runs each repeat from the same start). Added only for the demo's own in-memory switch."""
    collector = getattr(config, "collector", None)
    if not isinstance(collector, DemoCollector) or not hasattr(getattr(auto, "runner", None), "demo_initial"):
        return

    @app.post("/api/demo/agents/reset-autostart", include_in_schema=False)
    def demo_reset_autostart_route():
        demo_reset_autostart(auto, collector)
        return {"ok": True}


# --- B4: "your turn" and stuck demo runs (e2e controls, demo server only) and the builders the B4 tests share ---------------
def prompted(run, ts, source="user", *, claim="live"):
    """A turn.prompted as the hook ingest stores it (a claim, the hooks' source kind; `source` None: absent)."""
    from core.agents import hook_ingest
    event = schema.build_event("turn.prompted", agent_kind="claude-code", native_key=f"{run}:hook:UserPromptSubmit:{ts}",
                               ts=ts, observed_ts=ts, run_id=run, data={} if source is None else {"source": source},
                               source_kind=hook_ingest.SOURCE_KIND, adapter_version=hook_ingest.ADAPTER_VERSION,
                               attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = claim
    schema.validate_event(event)
    return event


def b4_tool_started(run, ts, tool_use_id, tool="Bash", *, parent=None):
    return _event("tool.started", kind="claude-code", key=tool_use_id, ts=ts, run=run,
                  data={"tool_use_id": tool_use_id, "tool": tool}, source="claude.transcript", parent=parent,
                  link="subagent" if parent else None)


def b4_tool_ended(run, ts, tool_use_id, ok=False, *, parent=None, **extra):
    return _event("tool.ended", kind="claude-code", key=f"end-{tool_use_id}", ts=ts, run=run,
                  data={"tool_use_id": tool_use_id, "ok": ok, **extra}, source="claude.transcript", parent=parent,
                  link="subagent" if parent else None)


def api_retry(run, ts, attempt, *, fatal=None, parent=None):
    data = {"kind": "api", "status": 529, "attempt": attempt, "max_attempts": 10}
    if fatal is not None:
        data["fatal"] = fatal
    return _event("error", kind="claude-code", key=f"err-{run}-{ts}", ts=ts, run=run, data=data,
                  source="claude.transcript", parent=parent, link="subagent" if parent else None)


B4_KINDS = ("finished", "stuck", "failing")
KEEP_ALIVE_S = 60.0  # the demo's working runs (main, side) are observed working this often, so a long e2e run never
KEEP_ALIVE_RUNS = (1, 6)  # sees them as stuck (no_activity after 10 minutes) and its counts stay as they start


def b4_events(collector: "DemoCollector", kind: str) -> list[dict]:
    """One late run, at `now`: `finished` (its turn ended 30 s ago, the registry went idle: "your turn"), `stuck` (working,
    quiet for 15 minutes: no_activity) or `failing` (working, Bash failed five times in a row: tool_failures)."""
    now = collector.now()

    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    collector.raised += 1
    n = LATE_BASE + collector.raised
    run = run_id("claude-code", n)
    # (5.2 TP: the first-ever test run is in a project of its own, so the other raised runs lend it no history)
    project = DEMO_HASHES[1 if kind == "finished" else 2 if kind == "bg-progress-new" else 0]
    events = [started(run, at(minutes=30), project=project),
              info(run, at(minutes=30), demo_desktop_id(n)), status(run, at(minutes=20), "working"),
              usage(run, at(minutes=15), n * 10)]
    if kind == "finished":
        events += [usage(run, at(seconds=40), n * 10 + 1), turn_ended(run, at(seconds=30)),
                   status(run, at(seconds=29), "idle")]
    elif kind == HELD_DEMO_KIND:  # 5.2 BW: a turn held back by its test run, which ended 5 s ago: "your turn" now, with
        # "Finished · tests ended just now"
        held = bg_started(run, at(seconds=35), "tests")
        events += [usage(run, at(seconds=40), n * 10 + 1), turn_ended(run, at(seconds=30)),
                   status(run, at(seconds=29), "idle"), held, bg_ended(run, at(seconds=5), held["data"]["item"])]
    elif kind in BG_DEMO_KINDS:  # 5.2 BG: a finished turn whose background work is still going (no "your turn")
        late = kind in ("bg-eta-over", "bg-progress-over", "bg-progress-early", "bg-progress-stalled")
        opened = at(minutes=8) if late else at(seconds=35)  # 5.2 TL: over its usual 5 min by 3
        events += [usage(run, at(seconds=40), n * 10 + 1), turn_ended(run, at(seconds=30)),
                   status(run, at(seconds=29), "idle"), bg_started(run, opened, BG_DEMO_KINDS[kind])]
        if kind in TP_DEMO_KINDS:  # 5.2 TP: the run's live progress file, 2 s after its item opened
            tp_put_progress(collector, now - (timedelta(minutes=8) if late else timedelta(seconds=35)) +
                            timedelta(seconds=2), *TP_DEMO_KINDS[kind],
                            moved_ago=TP_STALLED_S if kind == "bg-progress-stalled" else 0)
        # 5.2 ETA: three earlier test runs of 4, 5 and 6 min: "usually 5" (not for the first-ever run: 5.2 TP)
        if kind in ("bg-eta", "bg-eta-over", *(k for k in TP_DEMO_KINDS if k != "bg-progress-new")):
            for begin, end in ((28, 24), (23, 18), (17, 11)):
                events += [bg_started(run, at(minutes=begin), "tests"),
                           bg_ended(run, at(minutes=end), bg_started(run, at(minutes=begin), "tests")["data"]["item"])]
    elif kind in FAMILY_DEMO_KINDS:
        events += family_demo_events(run, n, at, kind)
    elif kind == "failing":
        for i, seconds in enumerate((150, 120, 90, 60, 30)):  # stuck.TOOL_FAILURES_IN_A_ROW
            tool_id = f"toolu_demo{n:04x}{i}"
            events += [b4_tool_started(run, at(seconds=seconds + 5), tool_id), b4_tool_ended(run, at(seconds=seconds), tool_id,
                                                                                         error_kind="failed")]
    return events


BG_DEMO_KINDS = {"bg-tests": "tests", "bg-other": "other"}  # 5.2 BG: raise-b4?kind=bg-tests|bg-other (on demand only)
BG_DEMO_KINDS["bg-eta"] = "tests"  # 5.2 ETA: bg-tests with three finished test runs before it (an estimate shows)
BG_DEMO_KINDS["bg-eta-over"] = "tests"  # 5.2 TL: the same, its open run started 8 min ago: over its usual time
# 5.2 TP: bg-eta and bg-eta-over with a live progress file each: (done, total, failed). bg-progress: 62% (3,410 of
# 5,500), 33 s measured: past the pace floor, so its time left is its own rate's; bg-progress-over: 8 min in, past its
# usual 5, 5,200 of 5,500 with 3 failed: moving, so its own rate says the time left (never "over"); bg-progress-early:
# 8 min in with 200 of 5,500 (3%, under the pace floor): the history's words, "3 min over · +60%"
# planner fix: bg-progress-new: a first-ever test run (no history at all), 200 of 5,500: "3%" alone (no guess);
# bg-progress-stalled: 8 min in, 2,000 of 5,500, its counts unmoved for 3 min: no pace, the history's words
TP_DEMO_KINDS = {"bg-progress": (3410, 5500, 0), "bg-progress-over": (5200, 5500, 3),
                 "bg-progress-early": (200, 5500, 0), "bg-progress-new": (200, 5500, 0),
                 "bg-progress-stalled": (2000, 5500, 0)}
TP_STALLED_S = 180  # the stalled demo's counts last moved this long ago (past core.agents.eta.PACE_STALL_S)
BG_DEMO_KINDS.update({k: "tests" for k in TP_DEMO_KINDS})
TP_DEMO_DIR = "tp-progress"  # beside the demo store: a stand-in checkout whose .mc holds the demo's progress files


def tp_root(collector: "DemoCollector") -> Path:
    return Path(collector.path).parent / TP_DEMO_DIR


def tp_put_progress(collector: "DemoCollector", started: datetime, done: int, total: int, failed: int, *,
                    moved_ago: float = 0) -> None:
    """5.2 TP: a progress file as the recorder writes it (tools/test_record_pytest.write_progress), in the demo's
    stand-in checkout, written by this process (so its writer is alive), and the views' reader pointed there
    (core.agents.eta.PROGRESS: installed on the first raise only, so building the demo app changes nothing)."""
    import uuid
    from core.agents import eta
    from tools import test_record_pytest as recorder
    run = str(uuid.uuid4())
    body = {"v": recorder.PROGRESS_VERSION, "suite": recorder.SUITE, "run": run, "pid": os.getpid(),
            "started": to_ts(started), "tested": to_ts(started),
            "moved": to_ts(collector.now() - timedelta(seconds=moved_ago)),
            "updated": to_ts(collector.now()), "scope": "suite", "total": total,
            "done": done, "failed": failed}
    tp_root(collector).mkdir(exist_ok=True)
    recorder.write_progress(tp_root(collector) / recorder.RECORD_DIR / f"{recorder.PROGRESS_PREFIX}{run}.json", body)
    tp_install_reader(collector)


def tp_install_reader(collector: "DemoCollector") -> None:
    """5.2 TP: the views' progress reader points at the demo's stand-in checkout only. Called by the demo server's
    main() (start_keep_alive) before any request, so a real test run in this checkout never shows on the demo, and
    again on a progress raise (a test that builds the app without main())."""
    from core.agents import eta
    if not isinstance(eta.PROGRESS, eta.ProgressReader) or eta.PROGRESS.roots != (tp_root(collector),):
        eta.PROGRESS = eta.ProgressReader([tp_root(collector)])


def tp_refresh(collector: "DemoCollector") -> None:
    """5.2 TP: the demo's progress files say they were just updated and their counts just moved (the keep-alive's
    tick), so a long e2e run never sees them go stale or stalled. A file whose counts have not moved for a minute
    (the stalled demo) keeps its old `moved`: it stays stalled while its writer stays alive."""
    import json
    from tools import test_record_pytest as recorder
    folder = tp_root(collector) / recorder.RECORD_DIR
    for path in sorted(folder.glob(f"{recorder.PROGRESS_PREFIX}*.json")) if folder.is_dir() else ():
        try:
            body = json.loads(path.read_text(encoding="ascii"))
            moving = collector.now() - datetime.strptime(body["moved"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=timezone.utc) < timedelta(seconds=60)
            recorder.write_progress(path, {**body, "moved": to_ts(collector.now()) if moving else body["moved"],
                                           "updated": to_ts(collector.now())})
        except (OSError, ValueError):
            continue


def tp_clear(collector: "DemoCollector") -> None:
    """5.2 TP: the demo's progress files go with the reset (the runs they belonged to are gone)."""
    import shutil
    shutil.rmtree(tp_root(collector), ignore_errors=True)
HELD_DEMO_KIND = "held"  # 5.2 BW: raise-b4?kind=held (on demand only, so B4_KINDS' runs and counts stay as they are)
# 5.2 FE: raise-b4?kind=family (an idle session waiting on two helpers: one runs a test run, one works) and
# kind=waiting-bg (a session waiting for the user while its own test run goes on); on demand only
FAMILY_DEMO_KINDS = ("family", "waiting-bg")


def family_demo_events(run, n, at, kind) -> list[dict]:
    """5.2 FE: the late run's own events for FAMILY_DEMO_KINDS (after its start, info, working and usage): three
    finished test runs of 4, 5 and 6 min (the repo's history: "usually 5"), then either its turn's end and two
    subagents, one idle with a test run opened 35 s ago and one working, or a wait for the user's input while its own
    test run, opened 35 s ago, goes on."""
    events = []
    for begin, end in ((28, 24), (23, 18), (17, 11)):
        item = bg_started(run, at(minutes=begin), "tests")
        events += [item, bg_ended(run, at(minutes=end), item["data"]["item"])]
    if kind == "waiting-bg":
        return events + [usage(run, at(seconds=40), n * 10 + 1), bg_started(run, at(seconds=35), "tests"),
                         status(run, at(seconds=20), "waiting_input", "input needed")]
    events += [usage(run, at(seconds=60), n * 10 + 1), turn_ended(run, at(seconds=30)),
               status(run, at(seconds=29), "idle")]
    tester, worker = run_id("claude-code", n, "agent-fe-tests"), run_id("claude-code", n, "agent-fe-work")
    for sub in (tester, worker):
        events.append(started(sub, at(minutes=5), parent=run, link="subagent"))
    opened = bg_started(tester, at(seconds=35), "tests")
    opened = _event("bg.started", kind="claude-code", key=f"bg-{tester}-fe", ts=opened["ts"], run=tester,
                    data=opened["data"], source="claude.transcript", parent=run, link="subagent")
    events += [usage(tester, at(seconds=50), n * 10 + 2, parent=run), opened,
               _event("turn.ended", kind="claude-code", key=f"te-{tester}-fe", ts=at(seconds=30), run=tester,
                      data={"stop_reason": "end_turn"}, source="claude.transcript", parent=run, link="subagent"),
               usage(worker, at(seconds=10), n * 10 + 3, parent=run)]
    return events


def bg_ended(run, ts, item):
    """5.2 ETA: the end of the background item `item` at `ts` (its notice: a real end)."""
    return _event("bg.ended", kind="claude-code", key=f"bg-end-{run}-{item}", ts=ts, run=run, data={"item": item},
                  source="claude.transcript")


def bg_started(run, ts, label):
    """5.2 BG: a background item opened at `ts` (the item is an opaque hash, as the adapter's; the label a fixed enum)."""
    import hashlib
    item = "h:" + hashlib.sha256(f"{run}|{ts}|{label}".encode()).hexdigest()[:16]
    data = {"item": item, "label": label}
    if label == "tests":
        data["scope"] = "suite"  # 5.2 TL: the adapter says a test run's scope (one without is no ETA history)
    return _event("bg.started", kind="claude-code", key=f"bg-{run}-{ts}", ts=ts, run=run, data=data,
                  source="claude.transcript")


def b4_raise(collector: "DemoCollector", kind: str) -> int:
    store = Store(collector.path, Salt.fixed())
    try:
        store.append(b4_events(collector, kind if kind in B4_KINDS or kind in BG_DEMO_KINDS or kind == HELD_DEMO_KIND
                               or kind in FAMILY_DEMO_KINDS else "finished"))
    finally:
        store.close()
    return 1


def b4_reset(collector: "DemoCollector") -> None:
    """The demo store as it starts, and no "seen" marks, (HR) no hide marks and (5.3 E2b) no Mark finished marks (the
    stand-in's settings are in memory)."""
    import dataclasses
    from core.agents import quiet
    collector.agent_settings = dataclasses.replace(collector.agent_settings, seen=(), hidden_runs=(), finished_runs=(),
                                                   quiet=quiet.EMPTY)  # 5.2 SN/FO: no snoozes, focus off (5.3 E2b:
    # and no Mark finished marks)
    collector.desk.reset()  # 5.2 CM: not paired, nothing logged
    tp_clear(collector)  # 5.2 TP
    collector.demo_reset()


def b4_keep_alive(collector: "DemoCollector") -> None:
    """Every KEEP_ALIVE_S: the demo's working runs are observed working again (skipped while a wipe left the store
    empty, so the wipe spec still sees it empty). It stops when the demo folder is gone or the store can't be opened (a
    test's temp folder, removed after the test)."""
    import threading
    if not collector.path.exists():
        return
    try:
        store = Store(collector.path, Salt.fixed())
    except Exception:  # noqa: BLE001  (a demo convenience: never an error in someone else's thread)
        return
    try:
        if store.count():
            ts = to_ts(collector.now())
            store.append([status(run_id("claude-code", n), ts, "working") for n in KEEP_ALIVE_RUNS])
            tp_refresh(collector)  # 5.2 TP: the demo's live progress files stay fresh
    except Exception:  # noqa: BLE001
        return
    finally:
        store.close()
    timer = threading.Timer(KEEP_ALIVE_S, b4_keep_alive, (collector,))
    timer.daemon = True
    timer.start()


def add_b4_routes(app, collector: "DemoCollector") -> None:
    """POST /api/demo/agents/raise-b4?kind=finished|stuck|failing adds one late run; POST /api/demo/agents/reset-b4
    restores the demo store and clears the seen marks. The keep-alive is started by the demo server's main() only
    (start_keep_alive), never by building the app, so a test that builds it leaves no timer behind."""
    from starlette.requests import Request  # 5.2 RP: the demo reply's text comes in the body, parsed here

    @app.post("/api/demo/agents/raise-b4", include_in_schema=False)
    def demo_raise_b4(kind: str = "finished"):
        return {"ok": True, "added": b4_raise(collector, kind)}

    @app.post("/api/demo/agents/reset-b4", include_in_schema=False)
    def demo_reset_b4():
        b4_reset(collector)
        return {"ok": True}

    @app.post("/api/demo/agents/quiet-expire", include_in_schema=False)
    def demo_quiet_expire():  # 5.2 SN/FO: every snooze and a timed focus run out now (demo stand-in only)
        collector.quiet_expire()
        return {"ok": True}

    @app.post("/api/demo/agents/desk-command", include_in_schema=False)
    def demo_desk_command(command: str, target: str = "oldest", minutes: int | None = None,
                          expect: str | None = None, undo_of: str | None = None):
        """5.2 CM: stands in for the desk tool's signed POST /desk/command (demo stand-in only); answers the route's
        own body and its HTTP status as `status`."""
        status, body = collector.desk_command(command, target=int(target) if target.isdigit() else target,
                                              minutes=minutes, expect=expect, undo_of=undo_of)
        return {"status": status, **body}

    async def demo_desk_reply(request):  # (no annotation: this module's annotations are strings, see add_b8c_routes)
        """5.2 RP: stands in for the desk tool's reply (demo stand-in only). The text comes in the JSON body (never a
        query string): {"text", "target"?: "oldest-your-turn" | ref, "expect"?}. Answers the route's own body and its
        HTTP status as `status`. The body is parsed here, not by FastAPI, so a malformed one is never echoed back."""
        import json
        try:
            payload = json.loads(await request.body() or b"null")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return {"status": 400, "error": "bad request"}
        target = payload.get("target", "oldest-your-turn")
        if target == "first-main":  # (the desk naming one session by its ref, as it must when two wait; answered back)
            target = collector.first_main_ref()
            status, body = collector.desk_reply(payload.get("text"), target=target, expect=payload.get("expect"))
            return {"status": status, **body, "ref": target}
        status, body = collector.desk_reply(payload.get("text"), target=target, expect=payload.get("expect"))
        return {"status": status, **body}

    demo_desk_reply.__annotations__ = {"request": Request}
    app.post("/api/demo/agents/desk-reply", include_in_schema=False)(demo_desk_reply)

    app.state.b4_demo_collector = collector


def start_keep_alive(app) -> None:
    """The demo server's main(): start the keep-alive for the app's demo stand-in (nothing when there is none)."""
    import threading
    collector = getattr(app.state, "b4_demo_collector", None)
    if collector is None:
        return
    tp_install_reader(collector)  # 5.2 TP self-review: the demo server never reads the real checkouts' progress
    timer = threading.Timer(KEEP_ALIVE_S, b4_keep_alive, (collector,))
    timer.daemon = True
    timer.start()


# --- B7: the launcher on the demo server (the REAL core.agents.launcher over demo layers; nothing is started) --------------
# git, the Job layer, the CLI and Hello are stand-ins: DemoGit answers the few git calls the launcher makes (the template
# is this checkout's pipeline-templates/<id>.json; the "worktree" is a folder in the demo's temp directory), DemoJobs
# "runs" a launch for DEMO_RUN_S (it appends the run's board events to the demo store, then writes a result object into
# the stdout file and exits). Presence is NOT a stand-in: the launcher gets the demo collector's real B1 Presence (demo
# mode, which alone accepts the demo key the browser's demo signer holds: frontend/src/security/demoPresenceKey.ts), so
# a demo launch needs the demo key enrolled (Settings -> Security) and a real PKCS#1 v1.5 signature.
import threading as _threading  # noqa: E402  (B7: kept in this block)

DEMO_LAUNCH_REPO = "h:7a6b5c4d3e2f1a0b"  # the demo launch repo's id (a stand-in for the salted hash of its path)
DEMO_BASE_COMMIT = "0123456789abcdef0123" "456789abcdef01234567"
DEMO_CLI_VERSION = "2.1.330"
DEMO_RUN_S = 20.0
DEMO_PIPELINE_RUN_S = 6.0  # B8a: a pipeline step (its prompt names a brief) ends sooner, so a whole pipeline fits an e2e run
DEMO_BRIEFS = ("docs/briefs/demo-step.md", "docs/briefs/demo-tiny-fix.md")  # B8a: the brief picker's names (privacy off)
DEMO_CREATED_BASE = 132_000_000_000_000_000
_DEMO_LOCK = _threading.Lock()


class DemoPresenceProxy:
    """The demo collector's Presence, looked up on every use: /api/demo/presence/reset replaces it with a fresh one."""

    def __init__(self, collector: "DemoCollector"):
        self._collector = collector

    def __getattr__(self, name):
        return getattr(self._collector.presence(), name)


class DemoGit:
    """The launcher's git calls, answered for the demo (never runs git)."""

    def __init__(self, checkout: Path):
        self.checkout = checkout
        self.worktrees: dict[str, tuple[str, str]] = {}  # B8a: path -> (branch, head commit)
        self.snapshots = 0

    def __call__(self, cwd, args, *, timeout=None):
        from core.agents.launcher import GitResult
        b8a = self._b8a(cwd, args)
        if b8a is not None:
            return b8a
        if args[:2] == ["rev-parse", "--show-toplevel"]:
            return GitResult(0, str(cwd).encode())
        if args[:1] == ["rev-parse"]:
            return GitResult(0, (DEMO_BASE_COMMIT + "\n").encode())
        if args[:1] == ["show"]:
            name = args[-1].split(":", 1)[1]
            path = self.checkout / name
            return GitResult(0, path.read_bytes()) if path.is_file() else GitResult(128)
        if args[:1] == ["cat-file"]:
            target = args[-1].split(":", 1)[1]
            exists = target.startswith("docs/briefs/") and target.endswith(".md")
            return GitResult(0 if exists else 1, b"blob\n" if exists and args[1] == "-t" else b"")
        if args[:1] == ["ls-tree"]:
            return GitResult(0, b"")  # the demo base has no .claude/ and no .mcp.json
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return GitResult(0)
        if "worktree" in args:
            Path(args[-2]).mkdir(parents=True, exist_ok=False)
            self.worktrees[str(Path(args[-2]))] = (args[-3], args[-1])
            return GitResult(0)
        return GitResult(1)

    def _b8a(self, cwd, args):
        """B8a's git calls: the template and brief listings, `worktree list`, the snapshot commit and the review patch."""
        import hashlib
        from core.agents.launcher import COMMIT_RX, GitResult
        here = self.worktrees.get(str(Path(cwd)))
        if args[:1] == ["ls-tree"] and args[-1].endswith(":pipeline-templates"):
            names = sorted(p.name for p in (self.checkout / "pipeline-templates").glob("*.json"))
            return GitResult(0, "\0".join(names).encode() + b"\0")
        if args[:1] == ["ls-tree"] and args[-1] == "docs/briefs/":
            # b9b review R5: what `ls-tree --format=%(objectmode)%x09%(path) -z` prints (b9b A2 reads the mode)
            return GitResult(0, b"".join(f"100644\t{name}\0".encode() for name in DEMO_BRIEFS))
        if args[:2] == ["worktree", "list"]:
            blocks = [f"worktree {path}\0HEAD {head}\0branch refs/heads/{branch}\0"
                      for path, (branch, head) in self.worktrees.items()]
            return GitResult(0, "\0".join(blocks).encode())
        if args[:1] == ["symbolic-ref"]:
            return GitResult(0, f"refs/heads/{here[0]}\n".encode()) if here else GitResult(1)
        if "add" in args and "-A" in args:
            return GitResult(0 if here else 1)
        if "commit" in args and here:
            self.snapshots += 1
            head = hashlib.sha1(f"{cwd}:{self.snapshots}".encode()).hexdigest()
            self.worktrees[str(Path(cwd))] = (here[0], head)
            return GitResult(0)
        if args[:1] == ["rev-parse"] and args[-1].endswith("^{commit}"):
            ref = args[-1][:-len("^{commit}")]
            if ref == "HEAD" and here:
                return GitResult(0, (here[1] + "\n").encode())
            if COMMIT_RX.fullmatch(ref):
                return GitResult(0, (ref + "\n").encode())
            return None
        if "diff" in args and "--name-only" in args:  # (second review M1: what the change under review touches)
            return GitResult(0, b"demo.txt\0")
        if args[:2] == ["cat-file", "blob"]:  # the brief at the implementer's base, copied for the reviewer
            return GitResult(0, b"# Demo brief\n\nBuild the demo step.\n")
        if args[:1] == ["diff"]:
            dest = next(a[len("--output="):] for a in args if a.startswith("--output="))
            Path(dest).write_text(f"diff --git a/demo.txt b/demo.txt\n# demo patch {args[-2][:8]}..{args[-1][:8]}\n",
                                  encoding="utf-8")
            return GitResult(0)
        return None


class _DemoStdin:
    def __init__(self):
        self.closed = False
        self.data = b""

    def write(self, data: bytes) -> int:
        self.data += data  # kept in memory only (B8a: the demo "agent" reads its fix round and file names from it)
        return len(data)

    def close(self) -> None:
        self.closed = True


class _DemoProcess:
    def __init__(self, jobs: "DemoJobs", pid: int):
        self.jobs, self.pid, self.stdin = jobs, pid, _DemoStdin()

    def poll(self):
        return self.jobs.poll(self.pid)


class DemoJobs:
    """launch_jobs.WindowsJobs for the demo: no process. A launch "runs" DEMO_RUN_S, then writes a result into its stdout
    file and ends; terminate ends it at once (no result: the launcher reads it as stopped)."""

    def __init__(self, collector: "DemoCollector", mono=None):
        import time
        self.collector, self.mono = collector, mono or time.monotonic
        self.runs: dict[int, dict] = {}
        self.jobs: dict[int, set] = {}
        self.next = 4000
        self.closed = False  # s4-fix2: set by demo_reset_launches (this launcher is dropped)

    def breakaway(self):
        from core.agents.launch_jobs import Breakaway
        return Breakaway(False, 0, "not in a job")

    def create(self, name):
        self.next += 1
        self.jobs[self.next] = set()
        return self.next

    def open(self, name):
        return None  # the demo's launches never outlive the demo server

    def spawn(self, argv, *, cwd, env, stdout, job, flags, before_resume=None):
        from core.agents.launch_jobs import Spawned
        self.next += 1
        pid = self.next
        if before_resume is not None:
            before_resume(pid, DEMO_CREATED_BASE + pid)
        flag = "--session-id" if "--session-id" in argv else "--resume"
        session = argv[argv.index(flag) + 1]
        process = _DemoProcess(self, pid)
        self.runs[pid] = {"start": self.mono(), "out": stdout.name, "code": None, "session": session, "cwd": cwd,
                          "stdin": process.stdin}
        self.jobs[job].add(pid)
        if self.closed:  # s4-fix2: a start still under way when the launch reset dropped this launcher: ended at once,
            self.runs[pid]["code"] = 1  # no board event (it would land in the store the reset just put back)
        else:
            _demo_board(self.collector, session, "working")
        return Spawned(process, pid, DEMO_CREATED_BASE + pid)

    def poll(self, pid):
        import json
        run = self.runs[pid]
        took = DEMO_PIPELINE_RUN_S if b"docs/briefs/" in run["stdin"].data else DEMO_RUN_S
        if run["code"] is None and self.mono() - run["start"] >= took:
            with open(run["out"], "w", encoding="utf-8") as handle:
                json.dump({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                           "total_cost_usd": 0.0123, "duration_ms": int(took * 1000), "session_id": run["session"],
                           "result": "demo", "permission_denials": [{"tool_name": "Bash", "tool_input": {}}]}, handle)
            _demo_claims(run)
            run["code"] = 0
            _demo_board(self.collector, run["session"], "idle")
        return run["code"]

    def created(self, pid):
        run = self.runs.get(pid)
        return None if run is None or run["code"] is not None else DEMO_CREATED_BASE + pid

    def in_job(self, pid, created, job):
        return False

    def terminate(self, job):
        for pid in self.jobs.get(job, ()):
            if self.runs[pid]["code"] is None:
                self.runs[pid]["code"] = 1
                _demo_board(self.collector, self.runs[pid]["session"], "ended")
        return True

    def close(self, handle):
        pass


def _demo_claims(run: dict) -> None:
    """B8a: what the demo's agents write at their end. A reviewer (its worktree has review-diff.patch) asks for changes
    in fix round 0 and passes after; a fix round (it was given review-report.md) reports its counts."""
    import json
    import re
    folder = Path(run["cwd"])
    prompt = run["stdin"].data.decode("utf-8", "replace")
    found = re.search(r"fix round (\d+)", prompt)
    rnd = int(found.group(1)) if found else 0
    if (folder / "review-diff.patch").is_file():
        verdict = {"verdict": "changes", "findings": {"high": 0, "medium": 2, "low": 1}} if rnd == 0 else \
            {"verdict": "pass", "findings": {"high": 0, "medium": 0, "low": 1}}
        (folder / "review-report.md").write_text("# Demo review\n\nM1, M2, L1 (demo)\n", encoding="utf-8")
        (folder / "review-verdict.json").write_text(json.dumps(verdict), encoding="utf-8")
    elif (folder / "review-report.md").is_file():
        name = re.search(r"fix-result-[0-9a-f]{8}\.json", prompt)
        if name:
            (folder / name.group(0)).write_text(json.dumps({"fixed": 2, "skipped": 0}), encoding="utf-8")


def _demo_board(collector: "DemoCollector", session: str, state: str) -> None:
    """What the transcript and registry adapters would add for a launched run: its start, then its status."""
    run = schema.make_run_id("claude-code", session)
    ts = to_ts(collector.now())
    events = []
    if state == "working":
        events.append(started(run, ts, project=DEMO_HASHES[0], model="claude-haiku-4-5",
                              extra={"session_id": session, "permission_mode": "acceptEdits"}))
    events.append(status(run, ts, state) if state != "ended" else ended(run, ts, "cancelled"))
    if state == "idle":
        events.append(usage(run, ts, int(session.replace("-", "")[:6], 16)))
    _demo_append(collector, events)


def _demo_append(collector: "DemoCollector", events: list) -> None:
    store = Store(collector.path, Salt.fixed())
    try:
        store.append(events)
    finally:
        store.close()


def _demo_launcher(collector: "DemoCollector"):
    """The demo collector's launcher, made on first use (building the demo app starts nothing)."""
    import json
    from core.agents import launcher
    with _DEMO_LOCK:
        if getattr(collector, "_launcher", None) is not None:
            return collector._launcher
        folder = collector.path.parent
        repo = folder / "demo-launch-repo"
        repo.mkdir(exist_ok=True)
        settings_path = folder / launcher.SETTINGS_FILE
        if not settings_path.exists():
            doc = {"version": 1, "repos": [{"id": DEMO_LAUNCH_REPO, "path": str(repo), "name": "Demo launch repo"}]}
            settings_path.write_text(json.dumps(doc), encoding="utf-8")

        def none(_path):  # a demo temp folder: no ACLs to set or check
            return None

        from core.agents import projects
        repo_key = projects.project_key(str(repo))

        def demo_hash(value):
            """(display fix round) launched runs are named by their repo's project: the demo launch repo is the demo's
            first project, so the board keeps naming them as before."""
            return DEMO_HASHES[0] if value == repo_key else Salt.fixed().hash(value)

        made = launcher.Launcher(folder / launcher.LAUNCH_DIR, settings_path=settings_path, dashboard=ROOT,
                                 git=DemoGit(ROOT), jobs=DemoJobs(collector),
                                 cli=lambda: (Path("C:/demo/claude.exe"), DEMO_CLI_VERSION), presence=DemoPresenceProxy(collector),
                                 emit=lambda events: _demo_append(collector, events), hash_value=demo_hash,
                                 harden=none, check=none, worktrees=folder / "worktrees")
        made.harden_dir = none
        made.start()
        collector._launcher = made
        return made


def _demo_launches(self):
    from core.agents.api import CollectorAnswer
    if self.stopped:
        return CollectorAnswer("down")
    made = _demo_launcher(self)
    made.tick()  # the demo has no monitor thread: each poll moves the runs on
    return CollectorAnswer("ok", made.snapshot(), 200)


def _demo_launch(self, action: str, payload: dict):
    import json
    from core.agents.api import CollectorAnswer
    if self.stopped:
        return CollectorAnswer("down")
    made = _demo_launcher(self)
    method = {"prepare": made.prepare, "commit": made.commit, "stop": made.stop, "settings": made.change_settings,
              "options": made.options, "settings_prepare": made.prepare_settings,  # B8a
              "settings_commit": made.commit_settings}[action]
    status_code, body = method(json.loads(json.dumps(payload)))
    return CollectorAnswer("ok" if status_code == 200 else "error", body, status_code)


def _demo_load_launch_settings(self):
    from core.agents import launcher
    _demo_launcher(self)
    return launcher.load_settings(self.path.parent / launcher.SETTINGS_FILE, check=lambda _path: None)


DemoCollector.launches = _demo_launches
DemoCollector.launch = _demo_launch
DemoCollector.load_launch_settings = _demo_load_launch_settings


def demo_reset_launches(collector: "DemoCollector") -> int:
    """s4-fix2, demo server only: forget every demo launch and pipeline, then the demo store as it starts (B4's reset: no
    seen marks). The launch and pipeline specs call it after each test, so the runs they launched (a finished one is a
    "your turn" item in Needs you; one still running would turn idle later) never reach the next spec. A run still going
    is ended silently (no board event), the launcher is dropped with its state folder and worktrees, and the next launch
    call makes a fresh one. The launch settings (approved by the specs' beforeEach) are kept. Returns how many runs were
    still going."""
    import shutil
    from core.agents import launcher
    stopped = 0
    # review M1: the whole reset holds _DEMO_LOCK and drops the launcher LAST, so a launches poll meanwhile gets the old
    # (silenced) launcher or waits, and never builds a new one that would reload the state file being deleted
    with _DEMO_LOCK:
        made = getattr(collector, "_launcher", None)
        if made is not None:
            with made._lock:
                made.emit = lambda _events: None  # review M2: a tick of the dropped launcher (an in-flight poll) writes nothing
                made.jobs.closed = True
                for run in made.jobs.runs.values():
                    if run["code"] is None:
                        run["code"] = 1  # no result file, no board event
                        stopped += 1
            made.close()
            folder = collector.path.parent
            for name in (launcher.LAUNCH_DIR, "worktrees"):
                shutil.rmtree(folder / name, ignore_errors=True)
            if (folder / launcher.LAUNCH_DIR / launcher.STATE_FILE).exists():  # fix round N3: never a silent half reset
                import logging
                logging.getLogger(__name__).warning("demo launch reset: the launch state file survived")
                raise RuntimeError("the demo launch state survived the reset")
        b4_reset(collector)
        collector._launcher = None
    return stopped


# --- B8c: launch requests on the demo server (docs/briefs/s4-b8c-requests.md) ---------------------------------------------
# POST /api/demo/agents/request-launch stands in for an agent's signed POST /ingest/launch-request: the body goes to the
# REAL launcher's request_launch (the same checks, the same fixed errors). The dismiss action joins the demo collector's
# launch actions; DemoGit answers the two git calls the request's summary section makes; the launch reset also turns
# requests off again (a tightening: the specs' approval stays), so no spec inherits another's switch.
DEMO_CLAIMED_SESSION = "00000001-0000-4000-8000-000000000001"  # the demo board's first run ("Refactor the demo parser")
DEMO_BRIEF_BLOB = "89abcdef0123456789ab" "cdef0123456789abcdef"
DEMO_BRIEF_CHANGED = DEMO_BASE_COMMIT + " 2026-11-19T09:00:00+00:00"
_b8a_demo_git = DemoGit.__call__
_b8a_demo_launch = _demo_launch
_b8a_reset_launches = demo_reset_launches


def _b8c_demo_git(self, cwd, args, *, timeout=None, max_out=None):
    from core.agents.launcher import GitResult
    if "ls-files" in args:  # SG M1's nested-repo check before a snapshot: the demo worktree holds no gitlink or nested .git
        return GitResult(0, b"")
    if args[:3] == ["rev-parse", "--verify", "--quiet"] and ":" in args[-1]:  # the brief's blob at the request's base
        return GitResult(0, (DEMO_BRIEF_BLOB + "\n").encode())
    if args[:2] == ["log", "-1"] and "--format=%H %cI" in args:  # the commit that last changed the brief
        return GitResult(0, (DEMO_BRIEF_CHANGED + "\n").encode())
    if args[:4] == ["ls-tree", "-r", "-z", "--full-tree"]:  # brief_blob_ok: the demo briefs are plain files, no twins
        return GitResult(0, b"".join(f"100644 blob {DEMO_BRIEF_BLOB}\t{name}\0".encode() for name in DEMO_BRIEFS))
    return _b8a_demo_git(self, cwd, args, timeout=timeout)


def _b8c_demo_launch(self, action: str, payload: dict):
    if action != "requests_dismiss":
        return _b8a_demo_launch(self, action, payload)
    import json
    from core.agents.api import CollectorAnswer
    if self.stopped:
        return CollectorAnswer("down")
    status_code, body = _demo_launcher(self).dismiss_requests(json.loads(json.dumps(payload)))
    return CollectorAnswer("ok" if status_code == 200 else "error", body, status_code)


def demo_reset_launches(collector: "DemoCollector") -> int:  # noqa: F811 - B8c: B8a's reset, then requests off
    stopped = _b8a_reset_launches(collector)
    import json
    from core.agents import launcher
    with _DEMO_LOCK:
        path = collector.path.parent / launcher.SETTINGS_FILE
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return stopped
        if isinstance(doc, dict) and doc.pop("requests", None) is not None:
            path.write_text(json.dumps(doc), encoding="utf-8")
    return stopped


def add_b8c_routes(app, collector: "DemoCollector") -> None:
    from starlette.requests import Request

    async def demo_request_launch(request):  # (no annotation: this module's annotations are strings, see below)
        import json
        try:
            body = json.loads(await request.body() or b"null")
        except ValueError:
            body = None
        if collector.stopped:
            return {"status": 503, "error": "launcher unavailable"}
        status_code, answer = _demo_launcher(collector).request_launch(body)
        return {"status": status_code, **answer}

    # `from __future__ import annotations` makes a `request: Request` annotation a string FastAPI can't resolve here, so
    # the route is added with the annotation set as the class itself
    demo_request_launch.__annotations__ = {"request": Request}
    app.post("/api/demo/agents/request-launch", include_in_schema=False)(demo_request_launch)


DemoGit.__call__ = _b8c_demo_git
DemoCollector.launch = _b8c_demo_launch


# --- s4-ui: many launches for the Launched grouping (docs/briefs/s4-ui-tidy.md) ---------------------------------------------
# The Launched card lists the LAUNCHER's records (its snapshot), not store events, so the e2e plants them in the demo
# launcher: POST /api/demo/agents/plant-launches. One starting smoke launch (live: a tick never ends a "starting" record),
# a recent pipeline (3 steps, 2 h ago), a pipeline two days old (2 steps), and ended one-offs (34 smoke, 10 implementer):
# 50 in all, the most the backend serves. Records only (no events, no worktrees, no process); the launch reset
# (/api/demo/agents/reset-launches) forgets them with the rest.
S4UI_PIPELINES = ("5a1d00a1-0000-4000-8000-0000000000a1", "5a1d00a2-0000-4000-8000-0000000000a2")  # recent, two days old
S4UI_COUNTS = {"live": 1, "recent": 3, "old": 2, "smoke": 34, "implementer": 10}


def s4ui_records(now_wall: float) -> list:
    """The planted launch records (core.agents.launcher.Record), newest first, started relative to `now_wall`."""
    from core.agents import launcher
    out = []

    def record(hours_ago: float, *, template="smoke", status="ended", **extra):
        n = len(out) + 1
        started = now_wall - hours_ago * 3600
        iso = launcher.now_ts  # the launcher's own timestamp form
        ended = status == "ended"
        out.append(launcher.Record(
            launch_id=f"5a1d0000-1111-4000-8000-{n:012x}", run_id=f"5a1d0000-2222-4000-8000-{n:012x}",
            session_id=f"5a1d0000-2222-4000-8000-{n:012x}", template_id=template, template_version="a" * 64,
            repo_id=DEMO_LAUNCH_REPO, repo_path="", worktree="", branch="", base_commit="b" * 40, model="haiku",
            permission_mode="acceptEdits", may_run_commands=False, max_turns=30, wall_s=7200, status=status,
            started_wall=started, started_ts=iso(started), ended_ts=iso(started + 360) if ended else None,
            outcome="success" if ended else None, end_reason="completed" if ended else None,
            num_turns=3 if ended else None, total_cost_usd=0.12 if ended else None, **extra))

    record(0.2, status="starting")
    recent, old = S4UI_PIPELINES
    for i, (step, verdict) in enumerate((("implementer", None), ("second-reviewer", "changes"),
                                         ("second-reviewer", "pass"))):
        record(2 - i * 0.3, template=step, pipeline_id=recent, step=step, verdict=verdict)
    record(50, template="implementer", pipeline_id=old, step="implementer")
    record(49, template="second-reviewer", pipeline_id=old, step="second-reviewer", verdict="changes")
    for i in range(S4UI_COUNTS["smoke"]):
        record(3 + i)
    for i in range(S4UI_COUNTS["implementer"]):
        record(3.5 + i, template="implementer")
    return out


def demo_plant_launches(collector: "DemoCollector") -> int:
    """s4-ui, demo server only: put the planted records into the demo launcher (in memory). Returns how many."""
    made = _demo_launcher(collector)  # (takes _DEMO_LOCK itself: the lock is not reentrant)
    records = s4ui_records(made.wall())
    # (second review L4) under _DEMO_LOCK, as the reset is: a reset meanwhile drops the launcher, and the records then go
    # nowhere instead of into a launcher being torn down
    with _DEMO_LOCK:
        if getattr(collector, "_launcher", None) is not made:
            return 0
        with made._lock:
            for r in records:
                made._records[r.launch_id] = r
    return len(records)

# --- B8b: scores, a script loop and a stage-end checks step (docs/briefs/s4-b8b-scores.md) -------------------------------
# Store events only (as B6b seeds its pipeline; never through the demo launcher): a script loop that reported through the
# ingest channel (two ended iterations with client scores, one on the holdout split; the loop itself idle, never stuck or
# in Needs you), and a short pipeline
# of its own whose review passed and whose stage-end checks then ran and passed (a failed run would sit in Needs you for a
# day and change the other specs' counts; Vitest covers the failing case): its commands,
# its dashboard score and its end (under Recent pipelines). No Needs-you count or older-idle line changes.
B8B_LOOP = 0x30  # the loop; its iterations are 0x31 and 0x32
B8B_PIPELINE = "b8b00000-0000-4000-8000-0000000000f1"
B8B_LAUNCHES = ("b8b00001-0000-4000-8000-000000000001", "b8b00002-0000-4000-8000-000000000002",
                "b8b00003-0000-4000-8000-000000000003")  # implementer, review (pass), stage-end checks
B8B_STEPS = (0x33, 0x34)  # the agent steps' sessions; the checks run is the script run 0x35
B8B_CHECKS = 0x35
B8B_COMMANDS = (("install", None, ["pnpm", "install", "--frozen-lockfile", "--offline", "--store-dir", "{pnpm_store}"],
                 0, {}, 4_000),
                ("pytest", "pytest", ["python", "-m", "pytest", "-q"], 0,
                 {"pytest_passed": 1234, "pytest_skipped": 3}, 300_000),
                ("verify", "verify", ["pnpm", "verify"], 0, {"vitest_passed": 512}, 40_000),
                ("e2e", "e2e", ["pnpm", "e2e"], 0, {"e2e_passed": 40, "e2e_flaky": 1}, 126_000))


def _script_event(etype, run, ts, native, data, *, source="script.client", auth="ingest-token", parent=None,
                  root=None, link=None):
    return schema.build_event(etype, agent_kind=schema.AGENT_KIND_SCRIPT, native_key=native, ts=ts, observed_ts=ts,
                              run_id=run, data={k: v for k, v in data.items() if v is not None}, source_kind=source,
                              adapter_version=ADAPTER, auth=auth, parent_run_id=parent, root_run_id=root or parent or run,
                              link=link)


def b8b_events(now: datetime) -> list[dict]:
    def at(**delta) -> str:
        return to_ts(now - timedelta(**delta))

    loop = run_id(schema.AGENT_KIND_SCRIPT, B8B_LOOP)
    one, two = run_id(schema.AGENT_KIND_SCRIPT, B8B_LOOP + 1), run_id(schema.AGENT_KIND_SCRIPT, B8B_LOOP + 2)
    events = [
        _script_event("run.started", loop, at(minutes=50), f"run:{loop}:started",
                      {"session_id": demo_session(B8B_LOOP), "script_name": "calendar eval loop"}),
    ]
    for run, n, start, scores in ((one, B8B_LOOP + 1, 48, (("dev", 0.82), ("holdout", 0.79))),
                                  (two, B8B_LOOP + 2, 38, (("dev", 0.88),))):
        kw = {"parent": loop, "root": loop, "link": "iteration"}
        events += [
            _script_event("run.started", run, at(minutes=start), f"run:{run}:started",
                          {"session_id": demo_session(n), "script_name": f"iteration {n - B8B_LOOP}"}, **kw),
            _script_event("run.status", run, at(minutes=start), f"run:{run}:working", {"status": "working"}, **kw),
        ]
        for i, (split, accuracy) in enumerate(scores):
            events.append(_script_event("eval.score", run, at(minutes=start - 2 - i), f"run:{run}:score:{i}", {
                "source": "client", "dataset_id": "calendar-v1", "dataset_version": "2026-11", "split": split,
                "metrics": {"accuracy": accuracy, "on_time_rate": round(accuracy - 0.05, 2), "n": 120},
                "checks": {"parses": True, "no_overlap": split == "dev"}, "primary": "accuracy",
                "direction": "higher", "slice": "weekday meetings"}, **kw))
        events.append(_script_event("run.ended", run, at(minutes=start - 8), f"run:{run}:ended",
                                    {"outcome": "success"}, **kw))
    # the loop itself is still open, seen idle once (no working-to-idle turn end, so no "finished" alert; on the board, its
    # iterations are in its Run details)
    events.append(_script_event("run.status", loop, at(minutes=5), f"run:{loop}:idle", {"status": "idle"}))

    impl, review, checks = B8B_LAUNCHES
    s1, s2 = B8B_STEPS
    p = B8B_PIPELINE
    # (minutes ago) implementer 160-140, review 138-130 (pass), stage-end checks 128-120 (all passed)
    events += [
        launched(s1, at(minutes=160), impl, pipeline=p, project=DEMO_HASHES[1]),
        started(run_id("claude-code", s1), at(minutes=160), project=DEMO_HASHES[1]),
        ended(run_id("claude-code", s1), at(minutes=140), "success"),
        launch_ended(s1, at(minutes=140), impl, duration_ms=20 * 60_000),
        launched(s2, at(minutes=138), review, step="second-reviewer", pipeline=p, parent_launch=impl,
                 project=DEMO_HASHES[1]),
        started(run_id("claude-code", s2), at(minutes=138), project=DEMO_HASHES[1]),
        ended(run_id("claude-code", s2), at(minutes=130), "success"),
        launch_ended(s2, at(minutes=130), review, duration_ms=8 * 60_000),
        verdict_event(s2, at(minutes=130), review, "pass"),
    ]
    run = run_id(schema.AGENT_KIND_SCRIPT, B8B_CHECKS)
    kw = {"source": "launcher", "auth": "internal"}
    events += [
        _script_event("run.launched", run, at(minutes=128), f"launch:{checks}", {
            "launch_id": checks, "template_id": "stage-end-checks", "template_version": B6B_TEMPLATE_VERSION,
            "pipeline_id": p, "step": "stage-end-checks", "params": {"slot": 6},
            "base_commit": "0123456789abcdef0123" "456789abcdef01234567", "repo": "h:7a6b5c4d3e2f1a0b",
            "limits": {"wall_s": 7200, "max_runs": 3}, "session_id": demo_session(B8B_CHECKS),
            "may_run_commands": True, "fix_round": 0, "parent_launch": review, "project": DEMO_HASHES[1],
            "kind": "script"}, **kw),
        _script_event("run.started", run, at(minutes=128), f"launch:{checks}:run.started",
                      {"session_id": demo_session(B8B_CHECKS), "script_name": "stage-end-checks",
                       "project_label": DEMO_HASHES[1]}, **kw),
        _script_event("run.status", run, at(minutes=128), f"launch:{checks}:working", {"status": "working"}, **kw),
    ]
    metrics, verdicts = {}, {}
    for i, (name, check, argv, code, counts, ms) in enumerate(B8B_COMMANDS):
        events.append(_script_event("checks.command", run, at(minutes=120), f"launch:{checks}:command:{i}", {
            "launch_id": checks, "index": i, "name": name, "check": check is not None, "argv": argv, "exit_code": code,
            "timed_out": False, "skipped": False, "duration_ms": ms, "counts": counts or None,
            "parsed_from": "run_output" if counts else None}, **kw))
        metrics.update(counts)
        if check is not None:
            verdicts[check] = code == 0
    metrics.update(checks_passed=sum(verdicts.values()), checks_total=len(verdicts))
    events += [
        _script_event("eval.score", run, at(minutes=120), f"launch:{checks}:score", {
            "source": "dashboard", "dataset_id": "stage-end-checks", "metrics": metrics, "checks": verdicts,
            "primary": "checks_passed", "direction": "higher", "launch_id": checks, "parsed_from": "run_output"}, **kw),
        _script_event("run.ended", run, at(minutes=120), f"launch:{checks}:run.ended",
                      {"outcome": "success", "duration_ms": 8 * 60_000, "exit_reason": "finished"}, **kw),
        _script_event("launch.ended", run, at(minutes=120), f"launch:{checks}:ended",
                      {"launch_id": checks, "outcome": "success", "end_reason": "completed",
                       "duration_ms": 8 * 60_000}, **kw),
    ]
    return sorted(events, key=lambda e: e["ts"])


_b6b_all_demo_events = all_demo_events


def all_demo_events(now: datetime) -> list[dict]:  # noqa: F811 - B8b: B6b's store plus the scores and the checks step
    return sorted(_b6b_all_demo_events(now) + b8b_events(now), key=lambda e: e["ts"])


# --- C1b: saved jobs on the demo server (docs/briefs/s5-c1b-jobs-ui.md) -----------------------------------------------------
# Fixtures, not the launcher's job path: the demo launch repo is not the dashboard's own checkout (the launcher lists jobs
# only for that), and the demo has no toolchain and no app to find a port for. So the job actions are answered here, with
# the REAL job templates (pipeline-templates/jobs/, parsed and validated by core.agents.jobs: the same params, bounds and
# refusal sentences) and a summary laid out line by line as the launcher's own. The demo server shows jobs but never runs
# one: a commit is refused with a sentence. POST /api/demo/agents/c1b-app-port?found=false turns the "no app port" case on
# (found=true back); POST /api/demo/agents/plant-jobs adds three ended job runs (a passed soak, a passed full test run and
# a failed soak) to the launcher's records AND the store (so their Run details open); the launch reset forgets them all.
C1B_JOB_IDS = ("full-tests", "soak")
C1B_APP_PORT = 8123
C1B_COMMITS = tuple(f"{n:02x}" * 20 for n in (0xC1, 0xC2, 0xC3, 0xC4))  # the commit picker's list, newest first
C1B_LAUNCHES = ("c1b00001-0000-4000-8000-000000000001", "c1b00002-0000-4000-8000-000000000002",
                "c1b00003-0000-4000-8000-000000000003")  # soak passed, full tests passed, soak failed
C1B_RUNS = (0x40, 0x41, 0x42)
C1B_REFUSED_COMMIT = "The demo server shows saved jobs but does not run them: nothing was started."
_C1B_STATE: dict = {"app_port": True, "pending": set()}


def c1b_job(job_id: str):
    """The real job template from this checkout (as the launcher parses it at the ref)."""
    import json
    from core.agents import jobs as saved_jobs
    from core.agents.launcher import TemplateError
    raw = (ROOT / saved_jobs.JOBS_DIR / f"{job_id}.json").read_bytes()
    return saved_jobs.parse_job_template(json.loads(raw), raw, job_id, TemplateError, own=True)


def c1b_job_options() -> list:
    """The options' jobs, as the launcher's _job_options lists them (a commit param with the commits it may pick)."""
    out = []
    for job_id in C1B_JOB_IDS:
        job = c1b_job(job_id)
        params = []
        for p in job.params:
            view = p.view()
            if p.type == "commit":
                view["choices"] = list(C1B_COMMITS)
            params.append(view)
        out.append({"id": job.id, "title": job.title, "version": job.version, "env": job.env,
                    "where": "worktree" if job.where else "export", "params": params})
    return out


def c1b_summary(job, values: dict, launch_id: str, wall_s: int, max_runs: int) -> str:
    """The job's Hello summary, line by line as core.agents.launcher._prepare_job builds it (privacy semi paths)."""
    from core.agents import jobs as saved_jobs
    from core.agents import stage_checks
    short = launch_id[:8]
    folder = f"%LOCALAPPDATA%\\MissionControl\\launch\\job-{launch_id}"
    lines = [f"Job: {job.title} ({job.id}), version {job.version[:12]}; a saved job, no model",
             *([f"About: {job.about}"] if job.about is not None else []),  # wi-i2
             f"Template source: HEAD @ {DEMO_BASE_COMMIT[:12]}",
             "Changed since last launch: first launch",
             f"Repository: Demo launch repo (id {DEMO_LAUNCH_REPO}), the dashboard's own launch repo"]
    if job.where is None:
        lines += [f"Code: the dashboard's committed code at {DEMO_BASE_COMMIT}, exported blob by blob (each checked "
                  f"against the commit, read-only) into a private folder (deleted at the end); never the working tree",
                  f"Folder: {folder}\\code"]
    else:
        lines += [f"Code: a new worktree at commit {values[job.where]} (branch mc/{job.id}-{short}); the code under test "
                  f"is that commit's and can run anything you can (any-command class)",
                  f"Worktree: %LOCALAPPDATA%\\MissionControl\\worktrees\\h-7a6b5c4d3e2f1a0b\\mc-{short} (it and its "
                  f"branch stay after the run, like every launch's)"]
    if job.env == "real":
        lines += ["Environment: real. Runs with your real profile: it can read the app secret (USERPROFILE, "
                  "LOCALAPPDATA and APPDATA are yours; the rest is built new from an allowlist)",
                  "The interpreter and its packages (the venv below) are not pinned by any commit"]
    else:
        lines.append("Environment: sandbox, built new from an allowlist (tool folders, the Windows folder, a temp home)")
    words = []
    for p in job.params:
        if p.type == "app_port":
            words.append(f"{p.name} {values[p.name]} (the app's port: found from its own signed request, checked with a "
                         f"signed health answer)")
        else:
            words.append(f"{p.name} {saved_jobs.text_of(values[p.name])}")
    lines.append("Params: " + ("; ".join(words) if words else "none"))
    python = "%USERPROFILE%\\Dashboard\\.venv\\Scripts\\python.exe"
    seconds = saved_jobs.timeouts(job, values)
    for i, (c, s) in enumerate(zip(job.commands, seconds), 1):
        what = f"check {c.check}" if c.check else "setup: a failure skips the rest"
        lines.append(f"Command {i} ({c.name}; {what}; in {c.cwd}; timeout {s} s = {c.timeout.words()}):")
        filled = {**values, "out_file": f"{folder}\\out\\summary-{i - 1}.json"}
        lines.append("  > " + " ".join([python, *(saved_jobs.render_arg(a, filled) for a in c.argv[1:])]))
    lines += [f"Programs: python {python}; node C:\\Program Files\\nodejs\\node.exe; git C:\\Program Files\\Git\\cmd\\"
              f"git.exe; pnpm %LOCALAPPDATA%\\pnpm\\pnpm.exe",
              "The allowlists cover only the top-level programs above, not what they run",
              f"Time: the commands' timeouts {sum(seconds)} s plus {stage_checks.WALL_MARGIN_S} s; wall limit {wall_s} s; "
              f"at most {max_runs} launched runs at once (this one counts)",
              "Results: exit codes, counts and the job's summary file (allowlisted numbers only, read then deleted); "
              "output is never kept"]
    return "\n".join(lines)


def _c1b_prepare(collector: "DemoCollector", payload) -> tuple[int, dict]:
    import hashlib
    import secrets
    import uuid
    from core.agents import jobs as saved_jobs
    from core.agents import launcher
    made = _demo_launcher(collector)
    if not isinstance(payload, dict) or set(payload) - launcher.JOB_PREPARE_KEYS \
            or not launcher.JOB_PREPARE_REQUIRED <= set(payload):
        raise launcher.LaunchError(400, "invalid request", "A job's launch takes a job id, a repo, params and privacy only.")
    if payload["repo"] != DEMO_LAUNCH_REPO:
        raise launcher.LaunchError(409, "not the dashboard", "Saved jobs run only in the dashboard's own launch repo.")
    if payload["job_id"] not in C1B_JOB_IDS:
        raise launcher.LaunchError(404, "no template", "No such job at the template ref.")
    job = c1b_job(payload["job_id"])
    if payload.get("template_version") not in (None, job.version):
        raise launcher.LaunchError(409, "version mismatch", "The job at that ref is not the version asked for.")
    try:
        values = saved_jobs.validate_params(job, payload["params"], lambda: list(C1B_COMMITS))
    except saved_jobs.JobError as error:
        raise launcher.LaunchError(400, error.error, error.message) from None
    for p in job.params:
        if p.type == "app_port":
            if not _C1B_STATE["app_port"]:
                raise launcher.LaunchError(409, "no app port", saved_jobs.NO_PORT)
            values[p.name] = C1B_APP_PORT
    settings = made.settings()
    refusal = saved_jobs.wall_refusal(sum(saved_jobs.timeouts(job, values)), settings.wall_s)
    if refusal is not None:
        raise launcher.LaunchError(409, refusal.error, refusal.message)
    launch_id = str(uuid.uuid4())
    summary = c1b_summary(job, values, launch_id, settings.wall_s, settings.max_runs)
    with _DEMO_LOCK:  # fix round L-e: the pending set is shared by the server's threads
        _C1B_STATE["pending"].add(launch_id)
    live = made.presence is not None and made.presence.available()
    return 200, {"ok": True, "launch_id": launch_id, "nonce": secrets.token_hex(16), "summary": summary,
                 "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                 "expires_in_s": launcher.PREPARE_TTL_S, "may_run_commands": True, "presence": live}


_b8c_demo_launch_c1b = DemoCollector.launch


def _c1b_demo_launch(self, action: str, payload: dict):
    import json
    from core.agents import launcher
    from core.agents.api import CollectorAnswer
    if self.stopped:
        return CollectorAnswer("down")
    if action == "prepare" and isinstance(payload, dict) and "job_id" in payload:
        try:
            status_code, body = _c1b_prepare(self, json.loads(json.dumps(payload)))
        except launcher.LaunchError as error:
            status_code, body = error.answer()
        return CollectorAnswer("ok" if status_code == 200 else "error", body, status_code)
    pending = False
    if action == "commit" and isinstance(payload, dict):
        with _DEMO_LOCK:  # the check and the discard together: one commit per prepared job
            pending = payload.get("launch_id") in _C1B_STATE["pending"]
            _C1B_STATE["pending"].discard(payload.get("launch_id"))
    if pending:
        status_code, body = launcher.LaunchError(409, "demo only", C1B_REFUSED_COMMIT).answer()
        return CollectorAnswer("error", body, status_code)
    answer = _b8c_demo_launch_c1b(self, action, payload)
    if action == "options" and answer.state == "ok" and isinstance(answer.body, dict) \
            and isinstance(payload, dict) and payload.get("repo") == DEMO_LAUNCH_REPO:
        answer = CollectorAnswer("ok", {**answer.body, "jobs": c1b_job_options()}, answer.status)
    return answer


DemoCollector.launch = _c1b_demo_launch


def c1b_job_runs() -> list[dict]:
    """The planted job runs: launch id, run number, outcome, minutes ago, duration (s), job facts and commands."""
    soak_ok = {"passed": True, "minutes": 60, "ticks": 360, "missed_ticks": 0, "answers_ok": 1124,
               "answers_total": 1124, "ram_mb_max": 52.4, "ram_mb_budget": 80, "collector_restarts": 0,
               "every_answer_verified_and_ok": True, "collector_answered_every_tick": True, "ram_under_budget": True}
    soak_bad = {**soak_ok, "passed": False, "minutes": 30, "ticks": 180, "answers_ok": 551, "answers_total": 562,
                "ram_mb_max": 91.0, "every_answer_verified_and_ok": False, "ram_under_budget": False}
    soak_argv = ["python", "-I", "-S", "tools/agents_soak.py", "--minutes", "{minutes}", "--api",
                 "http://127.0.0.1:{api}", "--out", "{out_file}"]

    def command(name, argv, code, counts, seconds, check_kind=None):
        return {"index": 0, "name": name, "check": True, "argv": argv, "check_kind": check_kind,
                "exit_code": code, "timed_out": False, "skipped": False, "duration_ms": seconds * 1000,
                "counts": counts}

    return [
        {"launch_id": C1B_LAUNCHES[0], "n": C1B_RUNS[0], "outcome": "success", "ago_min": 95, "seconds": 3640,
         "job": {"id": "soak", "env": "real", "where": "export", "params": {"minutes": 60, "api": C1B_APP_PORT},
                 "summary": soak_ok, "summary_state": "ok"},
         "commands": [command("soak", soak_argv, 0, {}, 3640)]},
        {"launch_id": C1B_LAUNCHES[1], "n": C1B_RUNS[1], "outcome": "success", "ago_min": 70, "seconds": 840,
         "job": {"id": "full-tests", "env": "sandbox", "where": "worktree", "params": {"commit": C1B_COMMITS[0]},
                 "summary": None, "summary_state": None},
         "commands": [command("pytest", ["python", "-m", "pytest", "-q"], 0,
                              {"pytest_passed": 2931, "pytest_failed": 0, "pytest_skipped": 14}, 840, "pytest")]},
        {"launch_id": C1B_LAUNCHES[2], "n": C1B_RUNS[2], "outcome": "fail", "ago_min": 40, "seconds": 1830,
         "job": {"id": "soak", "env": "real", "where": "export", "params": {"minutes": 30, "api": C1B_APP_PORT},
                 "summary": soak_bad, "summary_state": "ok"},
         "commands": [command("soak", soak_argv, 1, {}, 1830)]},
    ]


def c1b_events(now: datetime) -> list[dict]:
    """The planted job runs' store events, as the launcher writes a job's (a script run on the launcher's path)."""
    events = []
    for r in c1b_job_runs():
        run = run_id(schema.AGENT_KIND_SCRIPT, r["n"])
        began = now - timedelta(minutes=r["ago_min"])
        start, end = to_ts(began), to_ts(began + timedelta(seconds=r["seconds"]))
        launch_id, job = r["launch_id"], r["job"]
        kw = {"source": "launcher", "auth": "internal"}
        events += [
            _script_event("run.launched", run, start, f"launch:{launch_id}", {
                "launch_id": launch_id, "template_id": job["id"], "template_version": B6B_TEMPLATE_VERSION,
                "params": {}, "base_commit": DEMO_BASE_COMMIT, "repo": DEMO_LAUNCH_REPO,
                "limits": {"wall_s": 7200, "max_runs": 3}, "session_id": demo_session(r["n"]),
                "may_run_commands": True, "fix_round": 0, "kind": "script",
                "job": {"env": job["env"], "where": job["where"], "params": job["params"]}}, **kw),
            _script_event("run.started", run, start, f"launch:{launch_id}:run.started",
                          {"session_id": demo_session(r["n"]), "script_name": job["id"]}, **kw),
            _script_event("run.status", run, start, f"launch:{launch_id}:working", {"status": "working"}, **kw),
        ]
        for c in r["commands"]:
            events.append(_script_event("checks.command", run, end, f"launch:{launch_id}:command:{c['index']}", {
                "launch_id": launch_id, "index": c["index"], "name": c["name"], "check": c["check"],
                "argv": c["argv"], "exit_code": c["exit_code"], "timed_out": False, "skipped": False,
                "duration_ms": c["duration_ms"], "counts": c["counts"] or None,
                "parsed_from": "run_output" if c["counts"] else None}, **kw))
        events += [
            _script_event("run.ended", run, end, f"launch:{launch_id}:run.ended",
                          {"outcome": r["outcome"], "duration_ms": r["seconds"] * 1000, "exit_reason": "finished"},
                          **kw),
            _script_event("launch.ended", run, end, f"launch:{launch_id}:ended", {
                "launch_id": launch_id, "outcome": r["outcome"], "end_reason": "completed",
                "duration_ms": r["seconds"] * 1000, "job_summary": job["summary"],
                "job_summary_state": job["summary_state"]}, **kw),
        ]
    return sorted(events, key=lambda e: e["ts"])


def demo_plant_jobs(collector: "DemoCollector") -> int:
    """C1b, demo server only: the ended job runs, in the demo launcher (records) and the demo store (events)."""
    from core.agents import launcher
    made = _demo_launcher(collector)  # (takes _DEMO_LOCK itself: the lock is not reentrant)
    now_wall = made.wall()
    records, version = [], B6B_TEMPLATE_VERSION
    for r in c1b_job_runs():
        started = now_wall - r["ago_min"] * 60
        records.append(launcher.Record(
            launch_id=r["launch_id"], run_id=run_id(schema.AGENT_KIND_SCRIPT, r["n"]), session_id=demo_session(r["n"]),
            template_id=r["job"]["id"], template_version=version, repo_id=DEMO_LAUNCH_REPO, repo_path="",
            worktree="", branch="", base_commit=DEMO_BASE_COMMIT, model="", permission_mode="", may_run_commands=True,
            max_turns=0, wall_s=7200, status="ended", started_wall=started, started_ts=launcher.now_ts(started),
            ended_ts=launcher.now_ts(started + r["seconds"]), outcome=r["outcome"], end_reason="completed",
            kind="script", commands=[dict(c) for c in r["commands"]], checks_passed=r["outcome"] == "success",
            job=dict(r["job"])))
    with _DEMO_LOCK:  # (as s4-ui's planting: a reset meanwhile drops the launcher, and nothing is planted)
        if getattr(collector, "_launcher", None) is not made:
            return 0
        with made._lock:
            for record in records:
                made._records[record.launch_id] = record
    store = Store(collector.path, Salt.fixed())
    try:
        store.append(c1b_events(collector.now()))
    finally:
        store.close()
    return len(records)


_b8c_reset_launches_c1b = demo_reset_launches


def demo_reset_launches(collector: "DemoCollector") -> int:  # noqa: F811 - C1b: B8c's reset, then the job fixtures' state
    stopped = _b8c_reset_launches_c1b(collector)
    with _DEMO_LOCK:  # after B8c's reset (which takes the lock itself, and it isn't re-entrant)
        _C1B_STATE["app_port"] = True
        _C1B_STATE["pending"].clear()
    return stopped


_s4ui_add_demo_routes = add_demo_routes


def add_demo_routes(app, config) -> None:  # noqa: F811 - C1b: every earlier route, then the job fixtures' two
    _s4ui_add_demo_routes(app, config)
    collector = getattr(config, "collector", None)
    if not isinstance(collector, DemoCollector):
        return

    @app.post("/api/demo/agents/c1b-app-port", include_in_schema=False)
    def demo_c1b_app_port(found: bool = True):
        _C1B_STATE["app_port"] = found
        return {"ok": True, "found": found}

    @app.post("/api/demo/agents/plant-jobs", include_in_schema=False)
    def demo_plant_jobs_route():
        return {"ok": True, "planted": demo_plant_jobs(collector)}


# --- C2u: the collector restart on the demo server (docs/briefs/s5-c2u-restart-ui.md) ---------------------------------------
# The restart option as C2 serves it (the REAL template, pipeline-templates/jobs/restart-collector.json, parsed by
# core.agents.jobs), a Hello summary laid out line by line as launcher._prepare_restart builds it (demo values: no real
# logon task, pid or helper is looked at), and three planted restart runs beside C1b's (the same plant-jobs route): a
# finished "ok" one, a "no health" one and one still handed to the helper. The demo never restarts anything: a commit is
# refused as every demo job's is. C1b's functions are looked up by name at call time, so rebinding them here extends them.
C2U_JOB_ID = "restart-collector"
C2U_LAUNCHES = ("c2b00001-0000-4000-8000-000000000001", "c2b00002-0000-4000-8000-000000000002",
                "c2b00003-0000-4000-8000-000000000003")  # ok, no health, still handed to the helper
C2U_RUNS = (0x43, 0x44, 0x45)
C2U_TASK = "MissionControlCollector"
C2U_RESTART_TASK = "MissionControlRestart"  # C2b: the restart helper's own task (an invented name, as C2U_TASK)
C2U_PID = 4242


def c2u_restart_option() -> dict:
    """The options' restart item, as api.c1a_job_options serves a special job."""
    job = c1b_job(C2U_JOB_ID)
    return {"id": job.id, "title": job.title, "version": job.version, "env": "real", "where": "special",
            "special": job.special, "params": []}


_c1b_job_options_c2u = c1b_job_options


def c1b_job_options() -> list:  # noqa: F811 - C2u: C1b's jobs, then the restart option (as the launcher lists it)
    return [*_c1b_job_options_c2u(), c2u_restart_option()]


def c2u_summary(job) -> str:
    """The restart's Hello summary, line by line as core.agents.launcher._prepare_restart builds it (privacy semi)."""
    root = "%USERPROFILE%\\Dashboard"
    return "\n".join([
        f"Job: {job.title} ({job.id}), version {job.version[:12]}; a dashboard job, no model",
        *([f"About: {job.about}"] if job.about is not None else []),  # wi-i2
        f"Template source: HEAD @ {DEMO_BASE_COMMIT[:12]}",
        "Changed since last launch: first launch",
        f"Repository: Demo launch repo (id {DEMO_LAUNCH_REPO}), the dashboard's own launch repo",
        "What happens: the collector stops; its logon task starts it again; running agents keep going (they are "
        "picked up again); the result shows on this run (for example: Restarted: ok, 14 s)",
        f"Logon task: {C2U_TASK} (registered and current)",
        f"Helper: started by its own task, {C2U_RESTART_TASK}, outside the collector's job (registered with autostart, "
        f"on demand only); it never stops anything itself",
        "The task runs: %LOCALAPPDATA%\\Programs\\Python\\Python315\\pythonw.exe -E -s -S -m core.agents.restart_helper "
        "--from-request (no window)",
        f"Its fixed values, in a request file the helper reads once and deletes (refused when over 60 s old): this "
        f"collector's pid {C2U_PID} (started 2026-11-22 09:00:00), the logon task, port 8000, the result file",
        "Result file: %LOCALAPPDATA%\\MissionControl\\restart-result.txt",
        "Request file: %LOCALAPPDATA%\\MissionControl\\restart-request.json",
        f"Runs from: {root} (the collector's own checkout, not an export at the ref)",
        "It waits up to 150 s for this collector to exit and up to 30 s for the logon task's old instance to end, "
        "starts the logon task once, then waits up to 60 s for a signed answer from a new collector",
        "Nothing else runs: no commands, no params; no run is stopped (the restart is refused while one would be)",
    ])


_c1b_prepare_c2u = _c1b_prepare


def _c1b_prepare(collector: "DemoCollector", payload) -> tuple[int, dict]:  # noqa: F811 - C2u: the restart, else C1b's
    import hashlib
    import secrets
    import uuid
    from core.agents import launcher
    if not isinstance(payload, dict) or payload.get("job_id") != C2U_JOB_ID:
        return _c1b_prepare_c2u(collector, payload)
    made = _demo_launcher(collector)
    if set(payload) - launcher.JOB_PREPARE_KEYS or not launcher.JOB_PREPARE_REQUIRED <= set(payload):
        raise launcher.LaunchError(400, "invalid request", "A job's launch takes a job id, a repo, params and privacy only.")
    if payload["repo"] != DEMO_LAUNCH_REPO:
        raise launcher.LaunchError(409, "not the dashboard", "Saved jobs run only in the dashboard's own launch repo.")
    job = c1b_job(C2U_JOB_ID)
    if payload.get("template_version") not in (None, job.version):
        raise launcher.LaunchError(409, "version mismatch", "The job at that ref is not the version asked for.")
    if payload["params"] != {}:
        raise launcher.LaunchError(400, "invalid params", "The params do not match the job's params.")
    launch_id = str(uuid.uuid4())
    summary = c2u_summary(job)
    with _DEMO_LOCK:  # (C1b's pending set: its commit is refused with the demo's sentence)
        _C1B_STATE["pending"].add(launch_id)
    live = made.presence is not None and made.presence.available()
    return 200, {"ok": True, "launch_id": launch_id, "nonce": secrets.token_hex(16), "summary": summary,
                 "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                 "expires_in_s": launcher.PREPARE_TTL_S, "may_run_commands": True, "presence": live}


def c2u_restart_runs() -> list[dict]:
    """The planted restart runs: launch id, run number, minutes ago, seconds, status, outcome and restart facts."""
    return [
        {"launch_id": C2U_LAUNCHES[0], "n": C2U_RUNS[0], "ago_min": 30, "seconds": 14, "status": "ended",
         "outcome": "success", "restart": {"state": "done", "word": "ok", "seconds": 14}},
        {"launch_id": C2U_LAUNCHES[1], "n": C2U_RUNS[1], "ago_min": 20, "seconds": 75, "status": "ended",
         "outcome": "fail", "restart": {"state": "done", "word": "no health", "seconds": 75}},
        {"launch_id": C2U_LAUNCHES[2], "n": C2U_RUNS[2], "ago_min": 1, "seconds": None, "status": "running",
         "outcome": None, "restart": {"state": "handed"}},
    ]


def c2u_events(now: datetime) -> list[dict]:
    """The planted restart runs' store events, as the launcher writes a restart's (no job facts, no commands, no score)."""
    events = []
    for r in c2u_restart_runs():
        run = run_id(schema.AGENT_KIND_SCRIPT, r["n"])
        began = now - timedelta(minutes=r["ago_min"])
        start = to_ts(began)
        launch_id = r["launch_id"]
        kw = {"source": "launcher", "auth": "internal"}
        events += [
            _script_event("run.launched", run, start, f"launch:{launch_id}", {
                "launch_id": launch_id, "template_id": C2U_JOB_ID, "template_version": c1b_job(C2U_JOB_ID).version,
                "params": {}, "base_commit": DEMO_BASE_COMMIT, "repo": DEMO_LAUNCH_REPO,
                "limits": {"wall_s": 7200, "max_runs": 3}, "session_id": demo_session(r["n"]),
                "may_run_commands": True, "fix_round": 0, "kind": "script"}, **kw),
            _script_event("run.started", run, start, f"launch:{launch_id}:run.started",
                          {"session_id": demo_session(r["n"]), "script_name": C2U_JOB_ID}, **kw),
            _script_event("run.status", run, start, f"launch:{launch_id}:working", {"status": "working"}, **kw),
        ]
        if r["status"] != "ended":
            continue
        end = to_ts(began + timedelta(seconds=r["seconds"]))
        events += [
            _script_event("job.result", run, end, f"launch:{launch_id}:result", {
                "launch_id": launch_id, "word": r["restart"]["word"], "seconds": r["restart"]["seconds"]}, **kw),
            _script_event("run.ended", run, end, f"launch:{launch_id}:run.ended",
                          {"outcome": r["outcome"], "duration_ms": r["seconds"] * 1000, "exit_reason": "finished"},
                          **kw),
            _script_event("launch.ended", run, end, f"launch:{launch_id}:ended", {
                "launch_id": launch_id, "outcome": r["outcome"], "end_reason": "completed",
                "duration_ms": r["seconds"] * 1000}, **kw),
        ]
    return sorted(events, key=lambda e: e["ts"])


_c1b_plant_jobs_c2u = demo_plant_jobs


def demo_plant_jobs(collector: "DemoCollector") -> int:  # noqa: F811 - C2u: C1b's job runs, then the restart runs
    """C2u, demo server only: C1b's planted job runs, then the restart runs (launcher records AND store events). The one
    still handed stays "running": with no restart hooks on the demo launcher nothing reads a result for it, and the
    script driver skips a run it has no state for."""
    from core.agents import launcher
    planted = _c1b_plant_jobs_c2u(collector)
    if planted == 0:  # (a reset meanwhile dropped the launcher: nothing planted)
        return 0
    made = _demo_launcher(collector)
    now_wall = made.wall()
    records = []
    for r in c2u_restart_runs():
        started = now_wall - r["ago_min"] * 60
        ended = r["status"] == "ended"
        records.append(launcher.Record(
            launch_id=r["launch_id"], run_id=run_id(schema.AGENT_KIND_SCRIPT, r["n"]), session_id=demo_session(r["n"]),
            template_id=C2U_JOB_ID, template_version=c1b_job(C2U_JOB_ID).version, repo_id=DEMO_LAUNCH_REPO, repo_path="",
            worktree="", branch="", base_commit=DEMO_BASE_COMMIT, model="", permission_mode="", may_run_commands=True,
            max_turns=0, wall_s=7200, status=r["status"], started_wall=started, started_ts=launcher.now_ts(started),
            ended_ts=launcher.now_ts(started + r["seconds"]) if ended else None, outcome=r["outcome"],
            end_reason="completed" if ended else None, kind="script", restart=dict(r["restart"])))
    with _DEMO_LOCK:
        if getattr(collector, "_launcher", None) is not made:
            return planted
        with made._lock:
            for record in records:
                made._records[record.launch_id] = record
    store = Store(collector.path, Salt.fixed())
    try:
        store.append(c2u_events(collector.now()))
    finally:
        store.close()
    return planted + len(records)
