"""wi-n: the mixed temp store the status route's counts and list are pinned against (tests/test_wi_n_status_matches_page.py).

One store holding every kind of run the Agents page sorts: approvals, an input wait, a failure, a client's failing script,
a quiet script, a loop with its sessions and a pending card, stuck runs (no activity, failed tools, and one with a tool
call open, which is not stuck yet), a hidden run with a subagent, a stale parent kept for its live child, an older idle
run, finished-not-seen and seen sessions, a side session with two subagents, the enterprise install's run, and a "no
project | claude | idle" run that the page leaves off (under the hidden run); after the second review, a transcript-only
session (on the board through _relevant clause 4 only) and an API-retry burst; for item 3, two `claude -p` runs (an
sdk-cli entrypoint, hooks only as claims that are not live), one finished and one waiting. Synthetic events only, times relative to a
fixed NOW; launcher and script events go through the collector's launch path, as the real ones do.
"""

from datetime import datetime, timedelta, timezone

from core.agents import agents_settings, schema
from core.agents.store import to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
ATLAS, BETA, GAMMA = "h:aaaaaaaaaaaaaaaa", "h:bbbbbbbbbbbbbbbb", "h:cccccccccccccccc"
SESSION = "1b6f8c1e-2f3a-4b5c-8d9e-0a1b2c3d4e5f"


def at(seconds: float) -> str:
    return to_ts(NOW - timedelta(seconds=seconds))


def cc(n: int, agent: str | None = None) -> str:
    return da.run_id("claude-code", 900 + n, agent)


def sc(n: int) -> str:
    return da.run_id("script", 900 + n)


def script(run_id, etype, ts, data, *, source="launcher", auth="internal", native=None, parent=None, link=None):
    return da._script_event(etype, run_id, ts, native or f"{run_id}:{etype}:{ts}", data, source=source, auth=auth,
                            parent=parent, link=link)


def info(run_id, ts, n, **data):
    return da._event("run.info", kind="claude-code", key=f"{run_id}:{ts}", ts=ts, run=run_id,
                     data={"desktop_id": da.demo_desktop_id(n), **data}, source="claude.desktop-index")


def finished(run_id, end=120, *, project=ATLAS, parent=None, link=None, prompt=True):
    """A session that worked, ended its turn `end` s ago and went idle (registry), after the user's prompt."""
    out = [da.started(run_id, at(3600), project=project, parent=parent, link=link),
           da.status(run_id, at(900), "working")]
    if prompt:
        out.append(da.prompted(run_id, at(880)))
    return out + [da.usage(run_id, at(end + 30), 1, parent=parent), da.turn_ended(run_id, at(end)),
                  da.status(run_id, at(end - 2), "idle")]


RUNS = {
    "approval": cc(1), "approval2": cc(2), "input": cc(3), "failed": cc(4), "stuck": cc(5), "tools": cc(6),
    "open_tool": cc(7), "working": cc(8), "idle": cc(9), "hidden": cc(10), "hidden_sub": cc(10, "agent-hs"),
    "no_project": cc(11), "stale_parent": cc(12), "stale_child": cc(12, "agent-sc"), "older": cc(13),
    "your_turn": cc(14), "seen": cc(15), "main": cc(16), "side": cc(17), "side_sub1": cc(17, "agent-s1"),
    "side_sub2": cc(17, "agent-s2"), "enterprise": cc(18), "loop_s1": cc(19), "loop_s2": cc(20),
    "client_fail": sc(1), "quiet_script": sc(2), "loop": sc(3),
    # second review: a transcript-only session (on the board through _relevant clause 4 only), an API-retry burst
    "transcript_only": cc(21), "retries": cc(22),
    # item 3: a `claude -p` (an sdk-cli entrypoint, its hooks only claims that are not live: the C9 shape), finished,
    # and one waiting for approval
    "headless": cc(23), "headless_wait": cc(24),
    # wi-o: a second loop with a project (BETA) and its `claude -p` calls filed under it (link "loop"): one by its
    # registry run.started, one by a C9 loop claim only (its transcript names no parent), one whose eval folder the user
    # renamed, a subagent of the first; and a link-"loop" run under a script run that is no loop
    "loop2": sc(4), "grader": cc(25), "grader_claim": cc(26), "grader_renamed": cc(27),
    "grader_sub": cc(25, "agent-g1"), "loop_not_loop": cc(28),
}
WIO_RUNS = ("loop2", "grader", "grader_claim", "grader_renamed", "grader_sub", "loop_not_loop")  # (only with wio=True)
EVAL1, EVAL2, EVAL3, EVAL4 = "h:dddddddddddddddd", "h:eeeeeeeeeeeeeeee", "h:ffffffffffffffff", "h:1111111111111111"
WIO_LABELS = {EVAL3: "Graders"}  # wi-o: the user's name for one grader's eval folder (no wi-n run uses that hash)


def sdk_started(run_id, ts, project=ATLAS):
    event = da.started(run_id, ts, project=project)
    event["agent"]["entrypoint"] = "sdk-cli"  # (its own transcript says so: source claude.transcript)
    return event


def review_events() -> list[dict]:
    """Second review R-N-1 / R-N-2: runs the page judged the same before wi-n (they are in the base's hash pins too)."""
    r = RUNS
    ev = [da.started(r["transcript_only"], at(1800), project=GAMMA), da.usage(r["transcript_only"], at(640), 1),
          da.turn_ended(r["transcript_only"], at(600)),  # no run.status, no hooks: only its transcript
          da.started(r["retries"], at(3600), project=ATLAS), da.status(r["retries"], at(400), "working"),
          da.usage(r["retries"], at(300), 1)]
    ev += [da.api_retry(r["retries"], at(200 - 30 * i), i + 1) for i in range(5)]  # 5 within 5 min, no progress since
    return ev


def item3_events() -> list[dict]:
    r = RUNS
    return [sdk_started(r["headless"], at(3600)), da.status(r["headless"], at(900), "working"),
            da.prompted(r["headless"], at(880), "sdk", claim="unknown"),  # never reaches the tracker (A5)
            da.usage(r["headless"], at(150), 1), da.turn_ended(r["headless"], at(120)),
            da.status(r["headless"], at(118), "idle"),
            sdk_started(r["headless_wait"], at(3600)), da.status(r["headless_wait"], at(400), "working"),
            da.prompted(r["headless_wait"], at(390), "sdk", claim="unknown"),
            da.status(r["headless_wait"], at(100), "waiting_approval", "permission prompt")]


def loop_claim(run_id, ts, loop) -> dict:
    """wi-o: a C9 loop claim: a hook event on a session the collector had never seen, with the loop link the ingest set
    after the launcher matched the marker (claim "unknown": the link reaches the tracker, never the status)."""
    from core.agents import hook_ingest
    event = schema.build_event("turn.prompted", agent_kind="claude-code", native_key=f"{run_id}:hook:prompt:{ts}", ts=ts,
                               observed_ts=ts, run_id=run_id, data={"source": "sdk"},
                               source_kind=hook_ingest.SOURCE_KIND, adapter_version=hook_ingest.ADAPTER_VERSION,
                               attribution="path", auth=hook_ingest.AUTH, parent_run_id=loop, root_run_id=loop,
                               link="loop")
    event["source"]["claim"] = "unknown"
    schema.validate_event(event)
    return event


def wio_events() -> list[dict]:
    """wi-o: the loop graders' adapter and hook events (all working: none needs you, none is Your turn)."""
    r = RUNS
    loop = r["loop2"]
    return [da.started(r["grader"], at(600), project=EVAL1, parent=loop, link="loop"),
            da.status(r["grader"], at(500), "working"), da.usage(r["grader"], at(20), 1),
            loop_claim(r["grader_claim"], at(590), loop),
            da.started(r["grader_claim"], at(600), project=EVAL2), da.usage(r["grader_claim"], at(25), 1),
            da.started(r["grader_renamed"], at(600), project=EVAL3, parent=loop, link="loop"),
            da.status(r["grader_renamed"], at(500), "working"), da.usage(r["grader_renamed"], at(22), 1),
            da.started(r["grader_sub"], at(300), parent=r["grader"], link="subagent", extra={"agent_type": "Explore"}),
            da.usage(r["grader_sub"], at(18), 1, parent=r["grader"]),
            da.started(r["loop_not_loop"], at(600), project=EVAL4, parent=r["quiet_script"], link="loop"),
            da.status(r["loop_not_loop"], at(500), "working"), da.usage(r["loop_not_loop"], at(24), 1)]


def wio_launch_events() -> list[dict]:
    """wi-o: the second loop's own run, as the loop wiring writes it (its repo's project, its name)."""
    loop = RUNS["loop2"]
    return [script(loop, "run.started", at(3600), {"session_id": "11111111-0000-4000-8000-000000000004",
                                                   "script_name": "loop calendar", "project_label": BETA}),
            script(loop, "loop.started", at(3600), {"version": 1, "iterations": 3, "best_of": 1, "cost_cap_usd": 5.0},
                   native=f"loop:{loop}:started"),
            script(loop, "run.status", at(3600), {"status": "working"})]


def adapter_events(item3: bool = True, wio: bool = False) -> list[dict]:
    """What the adapters and the hook ingest store (the collector's _store_batch path). `item3` False: without the runs
    wi-n's item 3 judges differently on the page (the hash pins of the factoring were taken at the base without them).
    `wio` True: with wi-o's loop graders (the wi-n pins and numbers are taken without them)."""
    return base_events() + review_events() + (item3_events() if item3 else []) + (wio_events() if wio else [])


def base_events() -> list[dict]:
    r = RUNS
    ev = [da.started(r["approval"], at(3600), project=ATLAS),
          da.status(r["approval"], at(300), "waiting_approval", "permission prompt"),
          da.started(r["approval2"], at(3600), project="l:Beta"),
          da.status(r["approval2"], at(200), "waiting_approval", "permission prompt"),
          da.started(r["input"], at(3600), project=GAMMA), da.status(r["input"], at(120), "waiting_input",
                                                                       "input needed"),
          da.started(r["failed"], at(3600), project=BETA), da.status(r["failed"], at(900), "working"),
          da.ended(r["failed"], at(600), "fail"),
          da.started(r["stuck"], at(3600), project=ATLAS), da.status(r["stuck"], at(1500), "working"),
          da.started(r["tools"], at(3600), project=ATLAS), da.status(r["tools"], at(400), "working"),
          da.started(r["open_tool"], at(3600), project=ATLAS), da.status(r["open_tool"], at(1200), "working"),
          da.b4_tool_started(r["open_tool"], at(900), "toolu_open1"),
          da.started(r["working"], at(3600), project=ATLAS), da.status(r["working"], at(30), "working"),
          da.started(r["idle"], at(3600), project=GAMMA), da.status(r["idle"], at(400), "working"),
          da.status(r["idle"], at(100), "idle"),
          # the hidden run (marked at 100 s ago, nothing meaningful since) and its subagent
          da.started(r["hidden"], at(3600), project=ATLAS), da.status(r["hidden"], at(200), "working"),
          da.started(r["hidden_sub"], at(3600), parent=r["hidden"], link="subagent", extra={"agent_type": "Explore"}),
          da.usage(r["hidden_sub"], at(150), 1, parent=r["hidden"]),
          # the "no project | claude | idle | 4 min" report's shape: a session with no project of its own (a side
          # session under the hidden run): the page leaves it off with its hidden parent, and so does the list
          da.started(r["no_project"], at(3600), parent=r["hidden"], link="side-session"),
          da.status(r["no_project"], at(400), "working"), da.status(r["no_project"], at(250), "idle"),
          # a stale parent (idle 7 h) kept on the board for its live subagent; an older idle run (8 h)
          da.started(r["stale_parent"], at(9 * 3600), project=ATLAS),
          da.status(r["stale_parent"], at(7 * 3600 + 60), "working"), da.status(r["stale_parent"], at(7 * 3600), "idle"),
          da.started(r["stale_child"], at(600), parent=r["stale_parent"], link="subagent",
                     extra={"agent_type": "general-purpose"}),
          da.usage(r["stale_child"], at(30), 1, parent=r["stale_parent"]),
          da.started(r["older"], at(9 * 3600), project=GAMMA), da.status(r["older"], at(8 * 3600), "idle"),
          *finished(r["your_turn"], 120), *finished(r["seen"], 300, project=GAMMA),
          # a side session (its parent is live) with two working subagents
          da.started(r["main"], at(3600), project=ATLAS), da.status(r["main"], at(40), "working"),
          *finished(r["side"], 90, parent=r["main"], link="side-session"),
          da.started(r["side_sub1"], at(80), parent=r["side"], link="subagent", extra={"agent_type": "Explore"}),
          da.usage(r["side_sub1"], at(20), 1, parent=r["side"]),
          da.started(r["side_sub2"], at(80), parent=r["side"], link="subagent", extra={"agent_type": "Plan"}),
          da.usage(r["side_sub2"], at(25), 2, parent=r["side"]),
          # the enterprise install's Code-tab session
          da.started(r["enterprise"], at(3600), project=ATLAS), da.status(r["enterprise"], at(45), "working"),
          info(r["enterprise"], at(3500), 18, instance="enterprise"),
          # a loop's own sessions (filed under it, link "loop"): one waits for approval, one works
          da.started(r["loop_s1"], at(600), parent=r["loop"], link="loop"),
          da.status(r["loop_s1"], at(60), "waiting_approval", "permission prompt"),
          da.started(r["loop_s2"], at(600), parent=r["loop"], link="loop"),
          da.usage(r["loop_s2"], at(15), 1)]
    for i in range(5):  # the last five results of one tool failed: stuck by the tool-failure rule
        ev += [da.b4_tool_started(r["tools"], at(101 - 10 * i), f"toolu_wn{i}"),
               da.b4_tool_ended(r["tools"], at(100 - 10 * i), f"toolu_wn{i}", False, error_kind="failed")]
    return ev


def launch_events(wio: bool = False) -> list[dict]:
    """What the launcher, the loop wiring and /ingest/report store (the collector's store_launch_events path)."""
    r = RUNS
    loop = r["loop"]
    return (wio_launch_events() if wio else []) + [
        script(r["client_fail"], "run.started", at(3600), {"session_id": "11111111-0000-4000-8000-000000000001"},
               source="script.client", auth="ingest-token"),
        script(r["client_fail"], "run.status", at(3600), {"status": "working"}, source="script.client",
               auth="ingest-token"),
        script(r["client_fail"], "run.ended", at(500), {"outcome": "fail"}, source="script.client",
               auth="ingest-token"),
        script(r["quiet_script"], "run.started", at(3600), {"session_id": "11111111-0000-4000-8000-000000000002",
                                                           "script_name": "stage-end-checks"}),
        script(r["quiet_script"], "run.status", at(1500), {"status": "working"}),
        script(loop, "run.started", at(3600), {"session_id": SESSION}),
        script(loop, "loop.started", at(3600), {"version": 1, "iterations": 3, "best_of": 1, "cost_cap_usd": 5.0},
               native=f"loop:{loop}:started"),
        script(loop, "run.status", at(3600), {"status": "working"}),
        script(loop, "loop.card", at(50), {"card": 1, "version": 1, "status": "pending"},
               native=f"loop:{loop}:card:1:pending"),
    ]


def settings() -> agents_settings.AgentsSettings:
    """Labels, titles off, the hidden run's mark, the seen run's mark (at its turn end), side sessions OFF. wi-o: plus
    the user's name for one grader's eval folder (WIO_LABELS; no wi-n run has that project, so their answers keep it out)."""
    base = agents_settings.AgentsSettings({ATLAS: "Atlas", **WIO_LABELS}, False, "file")
    import dataclasses
    return dataclasses.replace(base, hidden_runs=((RUNS["hidden"], at(100)),),
                               seen=((RUNS["seen"], at(299)),), side_sessions=False)


def everything(item3: bool = True, wio: bool = False) -> list[dict]:
    return adapter_events(item3, wio) + launch_events(wio)


assert schema.AGENT_KIND_SCRIPT == "script"
