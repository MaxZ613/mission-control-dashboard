"""Stage 5.2 BG: background work on the agent views ("Idle · tests running" / "Idle · background").

docs/briefs/s5-2-background-work.md. Synthetic transcripts and events only (tests/agents_fixtures.py shapes); no real
transcript, store or settings is opened. Covers: the classifier (each label, look-alikes), the adapter's starts and ends
(the flag, a result sent to the background, a background agent, a notice by task id or by tool use id, an enqueued
notice, a stop, a failed start, a "running" status), the privacy line (no command text, path, description or id in the
store, its cursors or any answer), the projection's sub-state (tests win, the end, the cap, the run's end, staleness, a
subagent waiting on its own background work), the Your turn wait, the page and the status route agreeing, and a restart
or refold giving the same state.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import agents_fixtures as fx
import pytest
import wi_n_fixtures as wn

from core.agents import api, collector, hook_ingest, schema, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.schema import make_run_id
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

# --- the classifier ------------------------------------------------------------------------------------------------------
TESTS = [
    "pytest",
    "pytest tests/test_x.py -q",
    "py.test -x",
    'MC_TEST_RECORD=0 "C:\\Users\\someone\\proj\\.venv\\Scripts\\python.exe" -m pytest -q',
    "$env:MC_TEST_RECORD='0'; & \".venv\\Scripts\\python.exe\" -m pytest tests -p no:cacheprovider",
    "python -m pytest",
    "python3 -I -X utf8 -m pytest tests",
    "py -3 -m unittest discover",
    "cd frontend && pnpm verify",
    "cd frontend; pnpm verify 2>&1 | tail -n 30",
    "pnpm -C frontend verify",
    "pnpm test",
    "pnpm run test:unit",
    "pnpm exec vitest run src/x.test.tsx",
    "pnpm exec playwright test e2e/agents-tree.spec.ts",
    "npx playwright test",
    "npx -y vitest",
    "npm test",
    "npm run test",
    "yarn test",
    "vitest run",
    "jest --ci",
    "cargo test --workspace",
    "go test ./...",
    "dotnet test",
    "uv run pytest -q",
    "poetry run pytest",
    "env CI=1 pytest",
    "time pytest -q",
    "cmd /c pnpm verify",
    "(cd frontend && pnpm test)",
    "git status && pytest -q",
    "echo start; pytest",
    "timeout 600 pytest -q",
    "timeout -s KILL 10m pnpm verify",
    'bash -c "pytest -q"',
    "sh -c 'cd frontend && pnpm test'",
    'powershell -NoProfile -Command "pytest tests"',
    'pwsh -c "npx vitest run"',
    "yarn workspace web test",
    "env -u FOO pytest",
    "env -i PATH=/usr/bin pytest",
    "nice -n 10 pytest",
    "uv run --with pytest-xdist pytest -n 4",
    "pnpm -w test",
    "pnpm -F web test",
    "npm -w web test",
    "cd frontend; if ($?) { pnpm verify }",
    "Set-Location x; if ($LASTEXITCODE -eq 0) { pytest -q } else { exit 1 }",
    "if true; then pytest; fi",
    "if pytest -q; then echo ok; fi",
    "for f in a b; do pytest $f; done",
    "while true; do vitest run; done",
    "if x; then echo; else pytest; fi",
    "if x; then echo; elif y; then pnpm test; fi",
    "! pytest -x",
    "{ echo ${X}; pytest; }",
    'cmd /c "set MC_TEST_RECORD=0 && pytest -q"',
    'cmd /c "cd frontend && pnpm verify"',
]
OTHERS = [
    "cat pytest.ini",
    "echo vitest",
    "echo 'pytest is great'",
    "ls tests/",
    "python tools/run_tests.py",
    "python C:\\work\\tests\\test_thing.py",
    "node test/run.js",
    "./tests/run-all.sh",
    "grep -r pytest .",
    "git commit -m \"run pytest\"",
    "Get-Content vitest.config.ts",
    "python -c \"import pytest\"",
    "python -m tools.mutation_check_notes --jobs 6",  # (5.2 WN: the mutation tool itself counts as tests now)
    "pnpm build",
    "pnpm dev",
    "npm install",
    "cargo build",
    "go build ./...",
    "playwright install chromium",
    "pytest-watch",
    "sleep 600",
    "timeout 600 sleep 1000",
    'bash -c "echo pytest"',
    "bash tests/run.sh",
    'powershell -Command "Get-Content pytest.ini"',
    "powershell -File tests/run.ps1",
    "command -v pytest",
    "yarn workspace web build",
    "uv run --with pytest python tools/x.py",
    "env -u PYTEST pnpm build",
    "if [ -f pytest.ini ]; then echo found; fi",
    "if (Test-Path pytest.ini) { Get-Content pytest.ini }",
    "for f in tests/*.py; do echo $f; done",
    "echo ${HOME}/pytest",
    "echo ${PYTEST}",
    "Get-ChildItem | ForEach-Object { $_.Name }",
    'cmd /c "echo pytest"',
    'cmd /c "type pytest.ini"',
    "while true; do sleep 1; done",
    "",
    "   ",
]


@pytest.mark.parametrize("command", TESTS)
def test_a_plain_test_runner_is_tests(command):
    assert ct.classify_command(command) == "tests"


@pytest.mark.parametrize("command", OTHERS)
def test_a_look_alike_or_any_other_command_is_other(command):
    assert ct.classify_command(command) == "other"


@pytest.mark.parametrize("value", [None, 7, ["pytest"], {"command": "pytest"}])
def test_a_command_that_is_not_text_is_other(value):
    assert ct.classify_command(value) == "other"


def test_the_classifier_returns_only_a_fixed_label():
    seen = {ct.classify_command(c) for c in TESTS + OTHERS + ["x" * 50_000, "pytest " + "a" * 50_000]}
    assert seen == {"tests", "other"} and seen <= schema.BG_LABEL


def test_a_long_command_is_classified_on_its_start():
    assert ct.classify_command("pytest " + "-k a " * 10_000) == "tests"
    assert ct.classify_command("echo " + "a" * ct.CLASSIFY_CHARS + "; pytest") == "other"  # past the cut


# --- transcript builders -------------------------------------------------------------------------------------------------
CANARY_CMD = "pytest tests/test_CANARYPATH_secret.py -k CANARYKEYWORD"
CANARY_DESC = "CANARY-DESCRIPTION run the suite"
CANARY_PROMPT = "CANARY-PROMPT do the review"
TASK = "bCANARYtask01"
AGENT_TASK = "aCANARYagent7f"
BASH_ID = "toolu_01BgBashAaaaaaaaaaaaaaaaa"
OTHER_ID = "toolu_01BgOtherBbbbbbbbbbbbbbbb"
AGENT_ID = "toolu_01BgAgentCccccccccccccccc"
SUB_TASK = "bSUBtask0042"
SUB_BASH = "toolu_01SubBashDddddddddddddddd"
NOW = fx.BASE + timedelta(seconds=90)
CANARIES = (CANARY_CMD, "CANARYPATH", "CANARYKEYWORD", CANARY_DESC, CANARY_PROMPT, TASK, AGENT_TASK, SUB_TASK,
            "CANARY-OUT", "C:\\Users\\someone")


def call(n, t, tool_id, name="Bash", *, command=CANARY_CMD, background=True, session=fx.SESSION, **extra):
    args = {"command": command, "description": CANARY_DESC} if name != "Agent" else \
        {"description": CANARY_DESC, "prompt": CANARY_PROMPT, "subagent_type": "general-purpose"}
    if background is not None:
        args["run_in_background"] = background
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": args}
    return fx.assistant(n, t, f"msg_01Bg{n:06d}", [block], stop="tool_use", session=session, **extra)


def launched(n, t, tool_id, task, *, agent=False, is_error=False, session=fx.SESSION, **extra):
    rec = fx.tool_result(n, t, tool_id, is_error=is_error, session=session, extra_top=extra)
    rec["message"]["content"][0]["content"] = (
        f"Command running in background with ID: {task}. Output is being written to: "
        f"C:\\Users\\someone\\AppData\\Local\\Temp\\CANARY-OUT\\{task}.output")
    if agent:
        rec["toolUseResult"] = {"isAsync": True, "status": "async_launched", "agentId": task,
                                "description": CANARY_DESC, "prompt": CANARY_PROMPT,
                                "outputFile": f"C:\\Users\\someone\\CANARY-OUT\\{task}.output"}
    elif task is not None:
        rec["toolUseResult"] = {"stdout": "", "stderr": "", "interrupted": False, "isImage": False,
                                "backgroundTaskId": task}
    return rec


def notice_text(task, tool_id=None, status="completed"):
    tool_line = f"<tool-use-id>{tool_id}</tool-use-id>\n" if tool_id else ""
    return (f"<task-notification>\n<task-id>{task}</task-id>\n{tool_line}"
            f"<output-file>C:\\Users\\someone\\CANARY-OUT\\{task}.output</output-file>\n<status>{status}</status>\n"
            f"<summary>Background command \"{CANARY_DESC}\" completed (exit code 0)</summary>\n</task-notification>")


def notice(n, t, task, tool_id=None, status="completed", session=fx.SESSION, **extra):
    return fx.envelope("user", n, t, session, message={"role": "user", "content": notice_text(task, tool_id, status)},
                       **extra)


def queued(t, task, tool_id=None, session=fx.SESSION):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": fx.at(t), "sessionId": session,
            "content": notice_text(task, tool_id)}


def end_turn(n, t, session=fx.SESSION, **extra):
    return fx.assistant(n, t, f"msg_01End{n:06d}", stop="end_turn", session=session, **extra)


def prompt(n, t):
    return fx.user_prompt(n, t)


def salt():
    return Salt.fixed()


def adapter(root, s=None):
    return ct.ClaudeTranscriptAdapter(root, s or salt(), clock=lambda: NOW)


def events_of(root, s=None) -> list:
    """The adapter's events from one full read (no store)."""
    out = []
    for batch in adapter(root, s).poll(lambda _cursor: None, force_flush=True):
        out += batch.events
    return out


def bg_events(events, etype=None):
    return [e for e in events if e["type"] in pj.BG_TYPES and (etype is None or e["type"] == etype)]


def main_run():
    return make_run_id("claude-code", fx.SESSION)


def sub_run():
    return make_run_id("claude-code", fx.SESSION, fx.AGENT)


def write_main(root, records):
    fx.write_jsonl(fx.main_path(root), [prompt(1, 1)] + records)


# --- the adapter: starts --------------------------------------------------------------------------------------------------
def test_a_background_test_command_starts_a_tests_item_and_keeps_nothing_else(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4)])
    found = bg_events(events_of(tmp_path))
    assert [e["type"] for e in found] == ["bg.started"]
    data = found[0]["data"]
    assert set(data) == {"item", "label", "scope"} and data["label"] == "tests" and data["scope"] == "focused"  # ETA (a file, -k)
    assert schema.HASH_RX.fullmatch(data["item"]) and found[0]["ts"] == fx.at(2)  # at the call, not its result
    assert found[0]["run_id"] == main_run() and found[0]["source"]["native_id"] == data["item"]
    assert found[0]["content_level"] == "none"


def test_a_background_non_test_command_is_other_and_an_agent_is_agent(tmp_path):
    write_main(tmp_path, [call(2, 2, OTHER_ID, command="pnpm dev"), launched(3, 3, OTHER_ID, "bOther1"),
                          call(4, 4, AGENT_ID, "Agent"), launched(5, 5, AGENT_ID, AGENT_TASK, agent=True),
                          end_turn(6, 6)])
    labels = [e["data"]["label"] for e in bg_events(events_of(tmp_path), "bg.started")]
    assert labels == ["other", "agent"]


def test_a_powershell_background_command_counts_like_bash(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID, "PowerShell", command="& .venv\\Scripts\\python.exe -m pytest -q"),
                          end_turn(3, 3)])
    assert [e["data"]["label"] for e in bg_events(events_of(tmp_path))] == ["tests"]


def test_a_foreground_call_starts_nothing_and_a_result_sent_to_the_background_does(tmp_path):
    write_main(tmp_path, [call(2, 2, OTHER_ID, command="pnpm build", background=None),
                          fx.tool_result(3, 3, OTHER_ID),  # an ordinary foreground result
                          call(4, 4, BASH_ID, background=False), launched(5, 5, BASH_ID, TASK),  # moved to the background
                          end_turn(6, 6)])
    found = bg_events(events_of(tmp_path))
    # (5.2 ETA fix round) it began at its call (4), not at the result that sent it to the background (5)
    assert [(e["type"], e["data"]["label"], e["ts"]) for e in found] == [("bg.started", "tests", fx.at(4))]


def test_an_agent_call_without_the_flag_is_no_background_work(tmp_path):
    write_main(tmp_path, [call(2, 2, AGENT_ID, "Agent", background=None), fx.tool_result(3, 9, AGENT_ID),
                          end_turn(4, 10)])
    assert bg_events(events_of(tmp_path)) == []


# --- the adapter: ends ----------------------------------------------------------------------------------------------------
def test_the_completion_notice_ends_the_item_by_task_id_or_by_tool_use_id(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), call(4, 4, OTHER_ID, command="sleep 9"),
                          end_turn(5, 5), notice(6, 30, TASK), notice(7, 40, "bUnknownTask", OTHER_ID)])
    found = bg_events(events_of(tmp_path))
    starts = {e["data"]["item"]: e for e in found if e["type"] == "bg.started"}
    ends = [e for e in found if e["type"] == "bg.ended"]
    assert len(starts) == 2 and {e["data"]["item"] for e in ends} == set(starts)
    by_item = {e["data"]["item"]: e for e in ends}
    assert sorted(e["ts"] for e in by_item.values()) == [fx.at(30), fx.at(40)]
    assert all(set(e["data"]) == {"item", "label", "how"} and e["data"]["how"] == "notice" for e in ends)  # (ETA)


def test_an_enqueued_notice_ends_it_at_the_queue_time_and_the_later_copy_adds_nothing(tmp_path, tmp_path_factory):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4),
                          queued(20, TASK), notice(5, 25, TASK)])
    ends = bg_events(events_of(tmp_path), "bg.ended")
    assert [e["ts"] for e in ends] == [fx.at(20)]  # the user record's copy finds the item closed: no second end


def test_a_running_status_a_stranger_s_notice_and_a_plain_queue_line_end_nothing(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4),
                          notice(5, 10, TASK, status="running"), notice(6, 11, "bSomeoneElse"),
                          {"type": "queue-operation", "operation": "enqueue", "timestamp": fx.at(12),
                           "content": "a plain prompt the user queued"},
                          {"type": "queue-operation", "operation": "dequeue", "timestamp": fx.at(13)}])
    assert [e["type"] for e in bg_events(events_of(tmp_path))] == ["bg.started"]


def test_a_stop_ends_the_item_it_names(tmp_path):
    stop = {"type": "tool_use", "id": "toolu_01StopEeeeeeeeeeeeeeeeeeee", "name": "KillShell",
            "input": {"shell_id": TASK}}
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4),
                          fx.assistant(5, 50, "msg_01Stop000005", [stop], stop="tool_use")])
    ends = bg_events(events_of(tmp_path), "bg.ended")
    assert [(e["ts"], e["data"]["label"]) for e in ends] == [(fx.at(50), "tests")]


def test_a_task_stop_ends_a_background_agent(tmp_path):
    stop = {"type": "tool_use", "id": "toolu_01StopFfffffffffffffffffff", "name": "TaskStop",
            "input": {"task_id": AGENT_TASK}}
    write_main(tmp_path, [call(2, 2, AGENT_ID, "Agent"), launched(3, 3, AGENT_ID, AGENT_TASK, agent=True),
                          fx.assistant(4, 60, "msg_01Stop000004", [stop], stop="tool_use")])
    ends = bg_events(events_of(tmp_path), "bg.ended")
    assert [(e["ts"], e["data"]["label"]) for e in ends] == [(fx.at(60), "agent")]


def test_a_background_start_that_fails_ends_at_its_result(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, None, is_error=True), end_turn(4, 4)])
    found = bg_events(events_of(tmp_path))
    assert [(e["type"], e["ts"]) for e in found] == [("bg.started", fx.at(2)), ("bg.ended", fx.at(3))]


def test_the_open_items_survive_a_poll_boundary_in_the_cursor(tmp_path):
    """A start in one poll, its notice in a later one: the cursor carries the open item (opaque keys and labels only)."""
    s = Store(":memory:", salt())
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4)])
    ingest_once(adapter(tmp_path), s, force_flush=True)
    fx.append_jsonl(fx.main_path(tmp_path), [notice(5, 30, TASK)])
    ingest_once(adapter(tmp_path), s, force_flush=True)  # a NEW adapter: only the stored cursor knows the item
    types = [e["type"] for e in s.iter_events() if e["type"] in pj.BG_TYPES]
    assert types == ["bg.started", "bg.ended"]
    s.close()


def test_a_reread_from_the_start_adds_no_duplicates(tmp_path):
    s = Store(":memory:", salt())
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), end_turn(4, 4), notice(5, 30, TASK)])
    ingest_once(adapter(tmp_path), s, force_flush=True)
    before = s.count()
    events = events_of(tmp_path)  # a read with no cursor at all (a reset): the same keys
    assert len(bg_events(events)) == 2
    s.append(events, None)
    assert s.count() == before
    s.close()


# --- privacy -----------------------------------------------------------------------------------------------------------------
def privacy_tree(root):
    """A session and its subagent, each with background work whose command, description, prompt, output path and ids
    are canaries."""
    fx.write_jsonl(fx.main_path(root), [
        prompt(1, 1), call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK),
        call(4, 4, AGENT_ID, "Agent"), launched(5, 5, AGENT_ID, AGENT_TASK, agent=True),
        call(6, 6, OTHER_ID, command=f"node CANARYPATH/server.js --name {CANARY_DESC}"),
        launched(7, 7, OTHER_ID, "bCANARYother"), end_turn(8, 8), queued(9, TASK), notice(10, 10, TASK)])
    sub = dict(isSidechain=True, agentId=fx.AGENT)
    fx.write_jsonl(fx.sub_path(root), [
        call(101, 20, SUB_BASH, **sub), launched(102, 21, SUB_BASH, SUB_TASK, **sub), end_turn(103, 22, **sub)])
    fx.write_meta(root)


def all_store_text(path) -> str:
    con = sqlite3.connect(path)
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return "\n".join(repr(row) for t in tables for row in con.execute(f'SELECT * FROM "{t}"'))
    finally:
        con.close()


def test_no_command_text_path_description_or_id_reaches_the_store_or_any_answer(tmp_path):
    root = tmp_path / "claude"
    privacy_tree(root)
    s = Store(tmp_path / "events.sqlite3", salt())
    ingest_once(adapter(root), s, force_flush=True)
    stored = [e for e in s.iter_events() if e["type"] in pj.BG_TYPES]
    assert {e["data"]["label"] for e in stored if e["type"] == "bg.started"} == {"tests", "agent", "other"}
    s.close()
    text = all_store_text(tmp_path / "events.sqlite3")  # every table: events, cursors, meta
    assert "bg.started" in text and '"bg"' in text  # the events and the cursor's open items are there...
    for canary in CANARIES:  # ...and nothing of the command, its description, the prompt, the paths or the task ids
        assert canary not in text, canary
    for raw in (BASH_ID, OTHER_ID, AGENT_ID, SUB_BASH):  # nor the calls' ids inside the BG events and cursor state
        assert all(raw not in json.dumps(e) for e in stored)
    # the answers: the page (privacy off, the most it ever shows) and the status route, list included
    view = api.AgentsView(tmp_path / "events.sqlite3", clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: wn.settings(), catch_up_runner=api.run_inline,
                          shadow_runner=api.run_inline)
    answers = [api.live(view, "off", NOW), api.attention(view, "off", NOW)]
    with Store(tmp_path / "events.sqlite3", salt()) as again:
        made = collector.Collector(again, {}, settings=wn.settings())
        made.rebuild()
        parts = sr.collector_counts(made, made.tracker.snapshot(NOW, relevant_only=True), NOW)
        service = sr.StatusService(store_path=None, launcher=lambda: None, counts=lambda: parts,
                                   wall=lambda: NOW.timestamp())
        answers.append(service.answer([], listing=True))
    blob = json.dumps(answers)
    for canary in CANARIES + (BASH_ID, OTHER_ID, AGENT_ID, SUB_BASH):
        assert canary not in blob, canary
    assert '"background": "tests"' in blob  # (and the answers did carry the state)


def test_the_cursor_keeps_only_opaque_keys_and_fixed_labels(tmp_path):
    root = tmp_path / "claude"
    privacy_tree(root)
    s = Store(":memory:", salt())
    got = []
    for batch in adapter(root).poll(lambda _c: None, force_flush=True):
        if batch.cursor is not None:
            got.append(batch.cursor.extra)
    s.close()
    kept = [x for x in got if any(k in x for k in ("bg", "bg_cmds", "bg_ids"))]
    assert kept, "the main transcript's cursor holds its open items"
    for extra in kept:
        for name in ("bg", "bg_cmds", "bg_ids"):
            for key, value in extra.get(name, {}).items():
                assert schema.HASH_RX.fullmatch(key) and key.startswith("h:")
                assert value in schema.BG_LABEL or (name == "bg_ids" and value.startswith("h:"))


def test_a_planted_cursor_value_is_dropped_when_read_back():
    state = ct._FileState.from_extra({"bg": {"h:0123456789abcdef": "tests", "/etc/passwd": "tests",
                                             "h:fedcba9876543210": "rm -rf /"},
                                      "bg_ids": {"h:0123456789abcdef": "not-a-key"}, "bg_cmds": "junk"})
    assert state.bg == {"h:0123456789abcdef": "tests"} and state.bg_ids == {} and state.bg_cmds == {}


def test_the_schema_takes_only_fixed_labels_and_a_hash():
    ok = da._event("bg.started", kind="claude-code", key="h:0123456789abcdef", ts=fx.at(1), run=main_run(),
                   data={"item": "h:0123456789abcdef", "label": "tests"}, source="claude.transcript")
    schema.validate_event(ok)
    for bad in ({"item": "h:0123456789abcdef", "label": "pytest -q"}, {"item": "toolu_01raw", "label": "tests"},
                {"item": "h:0123456789abcdef", "label": "tests", "command": "pytest"}, {"label": "tests"}):
        with pytest.raises(schema.SchemaError):
            da._event("bg.started", kind="claude-code", key="h:0123456789abcdef", ts=fx.at(1), run=main_run(),
                      data=bad, source="claude.transcript")
    assert schema.tags_table()["bg.started"] == {"item": "M_ID", "label": "M", "scope": "M",  # (ETA fix round)
                                                 "wait": "M", "limit_s": "M", "where": "M", "untimed": "M"}  # (5.2 BW; SL)
    assert schema.tags_table()["bg.ended"] == {"item": "M_ID", "label": "M", "agent_run": "M", "how": "M"}


# --- the projection ---------------------------------------------------------------------------------------------------------
T = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 4100)
SUB = da.run_id("claude-code", 4100, "agent-bg")
OTHER_RUN = da.run_id("claude-code", 4101)


def ago(seconds):
    return to_ts(T - timedelta(seconds=seconds))


def bg(etype, item, seconds, label="tests", run=RUN, parent=None):
    data = {"item": item} if label is None else {"item": item, "label": label}
    return da._event(etype, kind="claude-code", key=item, ts=ago(seconds), run=run, data=data,
                     source="claude.transcript", parent=parent, link="subagent" if parent else None)


def idle_run(run=RUN, end=60, **kw):
    """A session that worked and ended its turn `end` s ago (the registry went idle), after the user's prompt."""
    return [da.started(run, ago(3600), project=wn.ATLAS, **kw), da.status(run, ago(900), "working"),
            da.prompted(run, ago(880)), da.usage(run, ago(end + 30), 1), da.turn_ended(run, ago(end)),
            da.status(run, ago(end - 2), "idle")]


H1, H2, H3 = "h:1111111111111111", "h:2222222222222222", "h:3333333333333333"


def row(events, now=T, run=RUN, *, turns=True):
    return pj.StatusTracker(turns=turns).feed(events).snapshot(now)[run]


def test_an_open_background_test_after_the_turn_end_gives_tests_running():
    r = row(idle_run() + [bg("bg.started", H1, 120)])
    assert (r.status, r.background, pj.pill_of(r.status)) == ("idle", "tests", "idle")


def test_a_non_test_gives_background_and_an_agent_counts_as_background():
    assert row(idle_run() + [bg("bg.started", H1, 120, "other")]).background == "other"
    assert row(idle_run() + [bg("bg.started", H1, 120, "agent")]).background == "other"


def test_tests_win_when_both_are_open():
    events = idle_run() + [bg("bg.started", H1, 120, "other"), bg("bg.started", H2, 100, "tests"),
                           bg("bg.started", H3, 90, "agent")]
    assert row(events).background == "tests"


def test_its_end_returns_the_run_to_plain_idle():
    r = row(idle_run() + [bg("bg.started", H1, 120), bg("bg.ended", H1, 30)])
    assert (r.status, r.background) == ("idle", None)
    two = idle_run() + [bg("bg.started", H1, 120), bg("bg.started", H2, 110, "other"), bg("bg.ended", H1, 30)]
    assert row(two).background == "other"  # the tests ended, the other work goes on


def test_an_end_that_arrives_first_still_closes_it():
    assert row(idle_run() + [bg("bg.ended", H1, 30), bg("bg.started", H1, 120)]).background is None


def test_a_lost_end_is_closed_by_the_cap():
    start = pj.BG_CAP_S - 60
    events = [da.started(RUN, ago(start + 600), project=wn.ATLAS), da.status(RUN, ago(start + 10), "working"),
              bg("bg.started", H1, start), da.turn_ended(RUN, ago(start - 5)), da.status(RUN, ago(start - 6), "idle"),
              da.status(RUN, ago(60), "idle")]  # (a fresh observation keeps it from going stale)
    assert row(events).background == "tests"
    assert row(events, T + timedelta(seconds=61)).background is None  # past the cap


def test_a_lost_end_is_closed_by_the_run_ending():
    events = idle_run() + [bg("bg.started", H1, 120), da.ended(RUN, ago(20))]
    r = row(events)
    assert (r.status, r.background) == ("ended", None)
    # resumed afterwards: the item from before the end stays closed
    resumed = events + [da.status(RUN, ago(10), "working"), da.turn_ended(RUN, ago(5)), da.status(RUN, ago(4), "idle")]
    assert row(resumed).background is None


def test_a_lost_end_is_closed_by_staleness():
    events = [da.started(RUN, ago(8 * 3600), project=wn.ATLAS), da.status(RUN, ago(7 * 3600), "working"),
              da.turn_ended(RUN, ago(7 * 3600 - 5)), da.status(RUN, ago(7 * 3600 - 6), "idle"),
              bg("bg.started", H1, 3600)]  # (an item younger than the cap, on a run quiet for 7 h)
    r = row(events)
    assert r.stale and r.background is None
    assert RUN not in {n["run_id"] for g in pj.live_board(pj.StatusTracker().feed(events).snapshot(T)) for n in g["runs"]}


def test_working_and_waiting_runs_are_as_before():
    working = [da.started(RUN, ago(600), project=wn.ATLAS), da.status(RUN, ago(300), "working"),
               bg("bg.started", H1, 200)]
    r = row(working)
    assert (r.status, r.background) == ("working", None)
    waiting = working + [da.status(RUN, ago(100), "waiting_approval", "permission prompt")]
    r = row(waiting)
    assert (r.status, r.background) == ("waiting_approval", None)
    assert [i["run_id"] for i in pj.needs_attention({RUN: r}, T)] == [RUN]  # Needs you as before


def test_background_events_are_not_activity():
    """A notice's end must not make an idle run working (A3b's override) or revive a quiet one."""
    events = idle_run(end=200) + [bg("bg.started", H1, 300), bg("bg.ended", H1, 5)]
    r = row(events)
    assert (r.status, r.since, r.last_active) == ("idle", ago(198), ago(198))


def test_a_quiet_transcript_only_run_with_open_work_is_idle_not_gone():
    events = [da.started(RUN, ago(900), project=wn.ATLAS), da.usage(RUN, ago(600), 1), bg("bg.started", H1, 590),
              da.turn_ended(RUN, ago(580))]
    r = row(events)
    assert (r.status, r.background) == ("idle", "tests")
    assert RUN in {n["run_id"] for g in pj.live_board({RUN: r}) for n in g["runs"]}
    done = events + [bg("bg.ended", H1, 60)]
    assert row(done).status == "unknown"  # as before once it ends


def test_a_quiet_transcript_only_run_mid_turn_is_not_called_idle():
    """Its last activity is a tool call, not a turn end: it may be in a long foreground command, so it stays unknown."""
    events = [da.started(RUN, ago(900), project=wn.ATLAS), bg("bg.started", H1, 620), da.usage(RUN, ago(600), 1)]
    r = row(events)
    assert (r.status, r.background) == ("unknown", None)


def test_a_subagent_s_work_closes_when_its_session_exits():
    """The session (the family's root) ends after the subagent's test run began: its shells went with it, so the
    subagent is ended again, not an orphan "Idle · tests running" row."""
    events = sub_events() + [da.ended(RUN, ago(30))]
    rows = pj.StatusTracker().feed(events).snapshot(T)
    assert (rows[SUB].status, rows[SUB].background, rows[SUB].stale) == ("ended", None, False)
    relevant = pj.StatusTracker().feed(events).snapshot(T, relevant_only=True)
    assert all(relevant[k] == rows[k] for k in relevant)  # the relevant-only snapshot says the same
    assert SUB not in {c["run_id"] for g in pj.live_board(rows) for n in g["runs"] for c in n["children"]
                       if c["background"] is not None}
    later = events + [bg("bg.started", "h:6666666666666666", 10, run=SUB, parent=RUN)]  # begun after the exit (resumed)
    assert pj.StatusTracker().feed(later).snapshot(T)[SUB].background == "tests"


def test_a_session_exit_before_the_subagent_s_work_began_closes_nothing():
    events = idle_run() + [da.ended(RUN, ago(450)), da.started(SUB, ago(440), parent=RUN, link="subagent"),
                           bg("bg.started", "h:5555555555555555", 300, run=SUB, parent=RUN),
                           da.ended(SUB, ago(280), parent=RUN)]
    r = pj.StatusTracker().feed(events).snapshot(T)[SUB]
    assert (r.status, r.background) == ("idle", "tests")


def sub_events(end_obs=True):
    """A parent session idle after its turn, and a subagent that started a background test run, then ended its turn
    (its end observed: the hook's SubagentStop or the transcript's finish)."""
    out = idle_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"), da.usage(SUB, ago(400), 3, parent=RUN),
                        bg("bg.started", "h:5555555555555555", 300, run=SUB, parent=RUN)]
    if end_obs:
        out.append(da.ended(SUB, ago(280), parent=RUN))
    return out


def test_a_subagent_waiting_on_its_own_background_work_is_idle_under_its_parent():
    rows = pj.StatusTracker().feed(sub_events()).snapshot(T)
    assert (rows[SUB].status, rows[SUB].background, rows[SUB].since) == ("idle", "tests", ago(280))
    board = pj.live_board(rows)
    parent = next(n for g in board for n in g["runs"] if n["run_id"] == RUN)
    assert [(c["run_id"], c["status"], c["background"]) for c in parent["children"]] == [(SUB, "idle", "tests")]
    counts = pj.board_counts(board, rows)
    assert counts == {"working": 0, "waiting": 0, "idle": 2}  # the counts keep their shape: the page says "(1 background)"


def test_the_waiting_subagent_is_on_the_relevant_rows_too():
    tracker = pj.StatusTracker(turns=False).feed(sub_events())
    assert tracker.snapshot(T, relevant_only=True)[SUB].background == "tests"


def test_the_subagent_ends_when_its_background_work_closes():
    rows = pj.StatusTracker().feed(sub_events() + [bg("bg.ended", "h:5555555555555555", 30, run=SUB, parent=RUN)]
                                   ).snapshot(T)
    assert (rows[SUB].status, rows[SUB].background) == ("ended", None)
    assert SUB not in {c["run_id"] for g in pj.live_board(rows) for n in g["runs"] for c in n["children"]}


def test_a_failed_subagent_stays_failed():
    events = sub_events(end_obs=False) + [da.ended(SUB, ago(280), "fail", parent=RUN)]
    assert pj.StatusTracker().feed(events).snapshot(T)[SUB].status == "ended"


def test_the_subagent_cap_still_applies():
    later = T + timedelta(seconds=pj.BG_CAP_S)
    events = sub_events() + [da.usage(RUN, to_ts(later - timedelta(seconds=30)), 77)]
    assert pj.StatusTracker().feed(events).snapshot(later)[SUB].status == "ended"


def test_a_subagent_transcript_that_waits_on_its_own_test_run_shows_idle_with_tests_under_its_parent(tmp_path):
    """The shape seen live (2026-11-26): a subagent starts a long test run in the background and ends its turn. Read
    from the transcripts through the adapter, it is idle with tests under its parent (not gone), and the parent counts
    it inside."""
    root = tmp_path / "claude"
    privacy_tree(root)
    s = Store(":memory:", salt())
    ingest_once(adapter(root), s, force_flush=True)
    rows = pj.StatusTracker().feed(s.iter_events()).snapshot(NOW)
    s.close()
    sub = rows[sub_run()]
    assert (sub.status, sub.background, sub.stale) == ("idle", "tests", False)
    parent = next(n for g in pj.live_board(rows) for n in g["runs"] if n["run_id"] == main_run())
    assert [(c["run_id"], c["background"]) for c in parent["children"]] == [(sub_run(), "tests")]


def test_the_items_per_run_are_bounded_and_open_ones_outlive_closed_ones():
    events = idle_run() + [bg("bg.started", "h:aaaaaaaaaaaaaaaa", 500)]
    for i in range(pj.MAX_BG_ITEMS + 10):
        item = f"h:{i:016x}"
        events += [bg("bg.started", item, 400 - i, "other"), bg("bg.ended", item, 300 - i)]
    tracker = pj.StatusTracker().feed(events)
    assert len(tracker._runs[RUN].bg) <= pj.MAX_BG_ITEMS
    assert tracker.snapshot(T)[RUN].background == "tests"


# --- Your turn waits ----------------------------------------------------------------------------------------------------------
def test_your_turn_waits_while_background_work_is_open_and_lists_the_run_after():
    base = idle_run()
    assert [t.run_id for t in your_turn.your_turn(pj.StatusTracker().feed(base).snapshot(T), T)] == [RUN]
    open_ = base + [bg("bg.started", H1, 100)]
    assert your_turn.your_turn(pj.StatusTracker().feed(open_).snapshot(T), T) == []
    closed = open_ + [bg("bg.ended", H1, 10)]
    # 5.3 E2b item 1: no "continuing" label, so no wake hold: listed at the close as in 5.2 BW
    assert [t.run_id for t in your_turn.your_turn(pj.StatusTracker().feed(closed).snapshot(T), T)] == [RUN]


def test_stuck_waits_while_the_run_s_own_background_work_is_open():
    """5.3 E2b item 2 (was "stuck is as before"): a working run quiet for 48 min while its own background test run is
    open is waiting, not stuck; once that work ends, the quiet counts again."""
    from core.agents import stuck
    events = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(3000), "working"),
              bg("bg.started", H1, 2900)]
    rows = pj.StatusTracker().feed(events).snapshot(T)
    assert rows[RUN].status == "working" and rows[RUN].own_work == "tests" and rows[RUN].background is None
    assert stuck.stuck_runs(rows, T) == []
    rows = pj.StatusTracker().feed(events + [bg("bg.ended", H1, 2000)]).snapshot(T)
    assert rows[RUN].own_work is None and [s.rule for s in stuck.stuck_runs(rows, T)] == ["no_activity"]


# --- restarts and refolds -------------------------------------------------------------------------------------------------------
def mixed():
    return sub_events() + idle_run(OTHER_RUN, 40) + [bg("bg.started", H2, 100, "other", run=OTHER_RUN),
                                                     bg("bg.started", H3, 90, run=OTHER_RUN), bg("bg.ended", H3, 20,
                                                                                                  run=OTHER_RUN)]


def state_of(rows):
    return {r: (row.status, row.background, row.since) for r, row in rows.items()}


def test_a_refold_in_chunks_or_after_a_drop_gives_the_same_state():
    events = mixed()
    whole = state_of(pj.StatusTracker().feed(events).snapshot(T))
    chunked = pj.StatusTracker()
    for i in range(0, len(events), 3):
        chunked.feed(events[i:i + 3])
    assert state_of(chunked.snapshot(T)) == whole
    chunked.drop(OTHER_RUN)
    chunked.feed([e for e in events if e["run_id"] == OTHER_RUN])
    assert state_of(chunked.snapshot(T)) == whole
    twice = pj.StatusTracker().feed(events + events)  # the same events fed twice
    assert state_of(twice.snapshot(T)) == whole


def test_a_restart_rebuilds_the_same_state_from_the_store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    made = collector.Collector(s, {}, settings=wn.settings())
    made._store_batch(hook_ingest._Batch(mixed()))
    live = state_of(made.tracker.snapshot(T))
    made.rebuild()  # the collector's restart path: a new tracker from the store
    assert state_of(made.tracker.snapshot(T)) == live
    assert live[SUB][:2] == ("idle", "tests") and live[OTHER_RUN][:2] == ("idle", "other")
    s.close()


# --- the page and the status route agree ----------------------------------------------------------------------------------------
def page_backgrounds(live):
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = (n["pill"], n["background"])
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


@pytest.fixture
def mixed_store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    plain = da.run_id("claude-code", 4102)
    worker = da.run_id("claude-code", 4103)
    events = mixed() + idle_run(plain, 30) + [
        da.started(worker, ago(600), project=wn.ATLAS), da.status(worker, ago(100), "working"),
        bg("bg.started", "h:6666666666666666", 50, run=worker)]
    made = collector.Collector(s, {}, settings=wn.settings())
    made._store_batch(hook_ingest._Batch(events))
    yield s, made, {"plain": plain, "worker": worker}
    s.close()


def view_at(store):
    return api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page_of(store):
    return api.live(view_at(store), "full", T)


def test_the_page_and_the_status_route_agree(mixed_store):
    store, made, names = mixed_store
    live = page_of(store)
    turns = {t["run_id"] for t in api.attention(view_at(store), "full", T)["your_turn"]}
    page = page_backgrounds(live)
    assert page[SUB] == ("idle", "tests") and page[OTHER_RUN] == ("idle", "other") and page[RUN] == ("idle", None)
    # (5.2 FE: a working run's open test run is served too: the page shows its ring, the list its background)
    assert page[names["plain"]] == ("idle", None) and page[names["worker"]] == ("working", "tests")
    assert live["counts"] == {"working": 1, "waiting": 0, "idle": 4, "older_idle": 0}  # the same shape as before
    # the runs with background work open wait (OTHER_RUN), and so does RUN, the parent of SUB, whose test run is open
    assert turns == {names["plain"]}
    parts = sr.collector_counts(made, made.tracker.snapshot(T, relevant_only=True), T)
    ranked = dict(sr.ranked_rows(parts, []))
    want = {r: ("your_turn", None) if r in turns else ("idle" if pill == "idle" else "working", bg_)
            for r, (pill, bg_) in page.items()}
    assert {r: (row["status"], row["background"]) for r, row in ranked.items()} == want
    assert {k: parts[k] for k in ("working", "idle", "your_turn")} == {"working": 1, "idle": 4, "your_turn": 1}
    assert {k: parts[k] for k in ("working", "idle")} == {k: live["counts"][k] for k in ("working", "idle")}


def test_the_page_serves_background_from_the_shared_rule(mixed_store, monkeypatch):
    """One test per caller: the page's rows come from pj.background_of (a planted rule changes the page)."""
    store, _made, _names = mixed_store
    monkeypatch.setattr(pj, "background_of", lambda row: "other" if row.status == "idle" else None)
    assert {bg_ for pill, bg_ in page_backgrounds(page_of(store)).values() if bg_ and pill == "idle"} == {"other"}


def test_the_status_route_serves_background_from_the_shared_rule(mixed_store, monkeypatch):
    _store, made, _names = mixed_store
    monkeypatch.setattr(pj, "background_of", lambda row: "other" if row.status == "idle" else None)
    parts = sr.collector_counts(made, made.tracker.snapshot(T, relevant_only=True), T)
    assert {row["background"] for _r, row in sr.ranked_rows(parts, []) if row["status"] == "idle"} == {"other"}


def test_the_shared_rule_serves_background_only_on_an_idle_fresh_row_with_a_served_label():
    """pj.background_of guards every answer, whatever a row carries (a later pass may change a row's status)."""
    import dataclasses
    base = row(idle_run() + [bg("bg.started", H1, 120)])
    assert pj.background_of(base) == "tests"
    for changed in ({"status": "working"}, {"status": "waiting_input"}, {"status": "ended"}, {"stale": True},
                    {"background": "agent"}, {"background": "pytest -q"}):
        assert pj.background_of(dataclasses.replace(base, **changed)) is None, changed


def test_the_page_masks_nothing_it_needs_and_names_nothing_at_full(mixed_store):
    store, _made, _names = mixed_store
    for level in ("off", "semi", "full"):
        view = api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=wn.settings,
                              catch_up_runner=api.run_inline, shadow_runner=api.run_inline)
        assert page_backgrounds(api.live(view, level, T))[SUB] == ("idle", "tests")


def test_a_stale_ancestor_and_a_planted_label_carry_no_background_and_a_working_row_keeps_its_own():
    parts = {"agents": (sr.Candidate("r", "x", "claude", "working", None, 1.0, None, "tests"),
                        sr.Candidate("s", "y", "claude", "idle", None, 2.0, None, "other"),
                        sr.Candidate("u", "z", "claude", "idle", None, 3.0, None, "planted"))}
    rows = dict(sr.ranked_rows(parts, [ask_row()]))
    # (5.2 FE: a working row's background is served too: the page's ring, the list's field)
    assert rows["r"]["background"] == "tests" and rows["s"]["background"] == "other" and rows["u"]["background"] is None
    assert rows["0a1b2c3d-0000-4000-8000-0000000000aa"]["background"] is None
    stale = pj.RunStatus("x", "idle", None, ago(1), "observed", "unknown", None, "x", None, stale=True,
                         background="tests")
    assert sr.row_background("idle", stale) is None and sr.row_background("working", stale) is None


def ask_row():
    return {"request_id": "0a1b2c3d-0000-4000-8000-0000000000aa", "template_id": "implementer", "age_s": 5.0}


# --- the JSON row the editor panel mod sees (tools/agents_status.py --list --json) -------------------------------------------
def served_row(**over):
    base = {"label": "Atlas", "kind": "claude", "status": "idle", "minutes": 3, "reason": None, "ref": 0,
            "parent": None, "background": "tests", "eta": None, "work_ended_at": None, "work_label": None,
            "family": None}  # (5.2 ETA: + eta; BW: + work_*; FE: + family)
    base.update(over)
    return base


def test_the_tool_keeps_the_background_of_an_idle_row():
    assert tool.clean_agent(served_row(), 0) == served_row()
    assert tool.clean_agent(served_row(background=None), 0)["background"] is None
    assert tool.clean_agent(served_row(background="other"), 0)["background"] == "other"


@pytest.mark.parametrize("over", [{"background": "agent"}, {"background": "pytest -q"},
                                  {"background": "Tests"}, {"background": 1}])  # (5.2 FE: any status may have it)
def test_the_tool_drops_a_row_with_a_bad_background(over):
    assert tool.clean_agent(served_row(**over), 0) is None


def test_the_tool_keeps_a_row_from_a_collector_without_the_key_with_no_background():
    row = served_row()
    del row["background"]
    assert tool.clean_agent(row, 0) == {**served_row(), "background": None}
    row["extra"] = 1  # any other unknown key still drops the row
    assert tool.clean_agent(row, 0) is None


def test_the_tool_and_the_route_agree_on_the_enum():
    assert tool.ROW_BACKGROUNDS == sr.ROW_BACKGROUNDS == pj.BG_LABELS
    assert set(tool.ROW_KEYS) == {"label", "kind", "status", "minutes", "reason", "ref", "parent", "background",
                                  "eta", "work_ended_at", "work_label", "family"}  # (5.2 ETA: + eta; BW: + work_*)


def test_the_table_words_the_state():
    lines = tool.agents_table([served_row(), served_row(ref=1, label="Beta", background="other"),
                               served_row(ref=2, label="Gamma", background=None)], mark=">")
    assert "idle (tests running)" in lines[1] and "idle (background)" in lines[2]
    assert lines[3].split()[3] == "idle"


def test_the_json_line_carries_the_row_as_served():
    body = {"ok": True, "counts": {}, "agents": [served_row()]}
    code, result = tool.via_ingest(b"k", 9999, [], send=lambda *_a: ("ok", 200, body), listing=True)
    assert code == 0
    line = json.loads(tool.render(result, True))
    assert line["agents"] == [served_row()]


# --- fix round (docs/briefs/s5-2-background-work-review.md) ---------------------------------------------------------------
def exited_events():
    """A subagent waiting on its own test run, and its session (the family's root) exiting after the run began."""
    return sub_events() + [da.ended(RUN, ago(30))]


def test_finding_1_run_details_finish_their_rows_as_the_snapshot_does(tmp_path):
    events = exited_events()
    tracker = pj.StatusTracker().feed(events)
    snap = tracker.snapshot(T)
    assert (snap[SUB].status, snap[SUB].background) == ("ended", None)
    assert api._family_rows(tracker, SUB, T)[SUB] == snap[SUB] and api._family_rows(tracker, RUN, T)[SUB] == snap[SUB]
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    s.append(events)
    view = view_at(s)
    detail = api.run_detail(view, SUB, "off", T)
    assert (detail["run"]["status"], detail["run"]["background"]) == ("ended", None)
    parent = api.run_detail(view, RUN, "off", T)
    assert [(c["run_id"], c["status"], c["background"]) for c in parent["children"]] == [(SUB, "ended", None)]
    s.close()


def test_planner_b_run_details_carry_the_background_of_the_run_and_its_children(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    s.append(sub_events() + idle_run(OTHER_RUN, 40) + [bg("bg.started", H2, 100, "other", run=OTHER_RUN)])
    view = view_at(s)
    assert api.run_detail(view, SUB, "off", T)["run"]["background"] == "tests"
    assert api.run_detail(view, OTHER_RUN, "full", T)["run"]["background"] == "other"
    parent = api.run_detail(view, RUN, "off", T)
    assert [(c["run_id"], c["background"]) for c in parent["children"]] == [(SUB, "tests")]
    assert parent["run"]["background"] is None
    s.close()


def queued_attachment(t, task, tool_id=None, *, blocks=False, kind="queued_command"):
    text = notice_text(task, tool_id)
    value = [{"type": "text", "text": text}] if blocks else text
    return {"type": "attachment", "timestamp": fx.at(t), "sessionId": fx.SESSION, "uuid": f"att-{t:04d}",
            "attachment": {"type": kind, "prompt": value, "commandMode": "task-notification"}}


@pytest.mark.parametrize("blocks", [False, True])
def test_finding_2_a_notice_queued_mid_turn_as_an_attachment_ends_the_item(tmp_path, blocks):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK), call(4, 4, OTHER_ID, command="sleep 9"),
                          launched(5, 5, OTHER_ID, "bOTHERtask1"),
                          queued_attachment(40, TASK, blocks=blocks), queued_attachment(41, "bOTHERtask1", OTHER_ID)])
    ends = bg_events(events_of(tmp_path), "bg.ended")
    assert [(e["ts"], e["data"]["label"]) for e in ends] == [(fx.at(40), "tests"), (fx.at(41), "other")]
    for e in ends:
        assert set(e["data"]) == {"item", "label", "how"} and e["data"]["how"] == "notice"  # (ETA fix round)
        assert all(c not in json.dumps(e) for c in CANARIES + ("bOTHERtask1",))


def test_finding_2_other_attachments_are_still_ignored(tmp_path):
    write_main(tmp_path, [call(2, 2, BASH_ID), launched(3, 3, BASH_ID, TASK),
                          queued_attachment(40, TASK, kind="file"), queued_attachment(41, TASK, kind="todo")])
    assert bg_events(events_of(tmp_path), "bg.ended") == []


def stopped_tree(root, stop=True):
    """The main session starts a background agent (agentId = the subagent's id); the subagent starts its own background
    test run and ends its turn; then (stop) the main session stops the agent with TaskStop."""
    rows = [call(2, 2, AGENT_ID, "Agent"), launched(3, 3, AGENT_ID, fx.AGENT, agent=True)]
    if stop:
        block = {"type": "tool_use", "id": "toolu_01StopGgggggggggggggggggg", "name": "TaskStop",
                 "input": {"task_id": fx.AGENT}}
        rows.append(fx.assistant(4, 60, "msg_01Stop000004", [block], stop="tool_use"))
    write_main(root, rows)
    sub = dict(isSidechain=True, agentId=fx.AGENT)
    fx.write_jsonl(fx.sub_path(root), [call(101, 20, SUB_BASH, **sub), launched(102, 21, SUB_BASH, SUB_TASK, **sub),
                                       end_turn(103, 22, **sub)])
    fx.write_meta(root)


def test_finding_3_a_stopped_subagent_s_own_work_closes_with_it(tmp_path):
    """Decision: the parent's item for the agent ending (its TaskStop, or its notice) closes the subagent's items that
    began by then: a stopped subagent's shells go with it (not "a stop is like fail": a stop is no failure)."""
    for stop, want in ((False, "tests"), (True, None)):
        root = tmp_path / f"claude-{stop}"
        stopped_tree(root, stop)
        s = Store(":memory:", salt())
        ingest_once(adapter(root), s, force_flush=True)
        events = list(s.iter_events())
        s.close()
        if stop:
            end = next(e for e in events if e["type"] == "bg.ended" and e["run_id"] == main_run())
            assert end["data"]["agent_run"] == sub_run() and end["data"]["label"] == "agent"
        assert pj.StatusTracker().feed(events).snapshot(NOW)[sub_run()].background == want, stop
        assert pj.StatusTracker().feed(list(reversed(events))).snapshot(NOW)[sub_run()].background == want, stop


def test_finding_3_the_agent_s_end_closes_only_that_subagent_and_only_work_begun_by_then():
    other_sub = da.run_id("claude-code", 4100, "agent-two")
    events = sub_events() + [da.started(other_sub, ago(500), parent=RUN, link="subagent"),
                             bg("bg.started", "h:7777777777777777", 300, run=other_sub, parent=RUN),
                             da.ended(other_sub, ago(280), parent=RUN)]
    stop = da._event("bg.ended", kind="claude-code", key="h:8888888888888888", ts=ago(100), run=RUN,
                     data={"item": "h:8888888888888888", "label": "agent", "agent_run": SUB},
                     source="claude.transcript")
    rows = pj.StatusTracker().feed(events + [stop]).snapshot(T)
    assert (rows[SUB].status, rows[SUB].background) == ("ended", None)
    assert (rows[other_sub].status, rows[other_sub].background) == ("idle", "tests")
    later = events + [stop, bg("bg.started", "h:9999999999999999", 50, run=SUB, parent=RUN)]
    assert pj.StatusTracker().feed(later).snapshot(T)[SUB].background == "tests"  # begun after the stop (resumed)


def test_finding_3_the_cursor_keeps_only_opaque_agent_run_ids():
    state = ct._FileState.from_extra({"bg_runs": {"h:0123456789abcdef": sub_run(), "h:fedcba9876543210": "agent-x",
                                                  "toolu_raw": sub_run()}})
    assert state.bg_runs == {"h:0123456789abcdef": sub_run()}
    assert state.to_extra()["bg_runs"] == {"h:0123456789abcdef": sub_run()}


def test_finding_5_a_quiet_subagent_whose_session_exits_goes_back_to_unknown():
    """A quiet transcript-only subagent (no observed end) shown idle only for its work: when its session exits, it is
    unknown again (as it would be without the work), not a plain idle row."""
    turn_end = da._event("turn.ended", kind="claude-code", key=f"te-{SUB}", ts=ago(580), run=SUB,
                         data={"stop_reason": "end_turn"}, source="claude.transcript", parent=RUN, link="subagent")
    events = idle_run() + [da.started(SUB, ago(900), parent=RUN, link="subagent"), da.usage(SUB, ago(600), 3, parent=RUN),
                           bg("bg.started", "h:5555555555555555", 590, run=SUB, parent=RUN), turn_end]
    held = pj.StatusTracker().feed(events).snapshot(T)[SUB]
    assert (held.status, held.background, held.bg_promoted_from) == ("idle", "tests", "unknown")
    gone = pj.StatusTracker().feed(events + [da.ended(RUN, ago(30))]).snapshot(T)[SUB]
    assert (gone.status, gone.background, gone.bg_promoted_from) == ("unknown", None, None)


def test_planner_a_a_parent_waits_while_a_subagent_s_work_runs_at_any_depth():
    deeper = da.run_id("claude-code", 4100, "agent-deep")
    events = idle_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"), da.ended(SUB, ago(400), parent=RUN),
                           da.started(deeper, ago(450), parent=SUB, link="subagent"),
                           bg("bg.started", "h:5555555555555555", 300, run=deeper, parent=SUB),
                           da.ended(deeper, ago(280), parent=SUB)]
    rows = pj.StatusTracker().feed(events).snapshot(T)
    assert pj.background_of(rows[deeper]) == "tests" and pj.background_of(rows[RUN]) is None
    assert your_turn.background_families(rows) == {SUB, RUN}
    assert [t.run_id for t in your_turn.your_turn(rows, T)] == []
    done = events + [bg("bg.ended", "h:5555555555555555", 60, run=deeper, parent=SUB)]
    rows = pj.StatusTracker().feed(done).snapshot(T)
    assert [t.run_id for t in your_turn.your_turn(rows, T)] == [RUN]  # listed once that work ends


def test_planner_a_the_page_and_the_status_route_both_hold_the_parent(mixed_store):
    store, made, _names = mixed_store
    assert RUN not in {t["run_id"] for t in api.attention(view_at(store), "full", T)["your_turn"]}
    parts = sr.collector_counts(made, made.tracker.snapshot(T, relevant_only=True), T)
    assert dict(sr.ranked_rows(parts, []))[RUN]["status"] == "idle"  # not your_turn


def test_finding_6_your_turn_reads_the_shared_rule(monkeypatch):
    rows = pj.StatusTracker().feed(idle_run() + [bg("bg.started", H1, 120)]).snapshot(T)
    assert your_turn.your_turn(rows, T) == []
    monkeypatch.setattr(pj, "background_of", lambda row: None)
    assert [t.run_id for t in your_turn.your_turn(rows, T)] == [RUN]


def test_finding_7_no_planted_marker_reaches_the_logs_even_on_a_record_error(tmp_path, caplog, monkeypatch):
    import logging
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "claude"
    privacy_tree(root)
    s = Store(tmp_path / "events.sqlite3", salt())
    ingest_once(adapter(root), s, force_flush=True)

    def boom(command):
        raise ValueError(f"bad command {command} {CANARY_DESC} {TASK}")
    monkeypatch.setattr(ct, "classify_command", boom)
    root2 = tmp_path / "claude2"
    privacy_tree(root2)
    ingest_once(adapter(root2), s, force_flush=True)
    s.close()
    assert "record error: ValueError" in caplog.text  # the forced error inside the background path was logged...
    for canary in CANARIES + (BASH_ID, OTHER_ID, AGENT_ID, SUB_BASH, "bCANARYother"):
        assert canary not in caplog.text, canary  # ...by its type only
