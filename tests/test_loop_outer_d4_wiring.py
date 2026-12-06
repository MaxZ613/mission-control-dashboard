"""5.2 D4: the outer loop past the runner (docs/briefs/s5-2-d4-outer-loop.md; plan §7, §11, §13).

The lineage's three new lines (a free check's result, a piece of advice, what the user did next): once per change,
refold-safe, numbers and fixed labels only. The wiring on a real toy loop (the template's grader and fake model): the free
checks run first through `eval.py --ceiling`, names only at privacy off, and the next-action route. Every agent path
refuses a next action. The template's weighted error costs example is read by its grader.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from core.agents import api, collector, launcher, lineage as lg, loop_gates as G, loop_runner as lr, schema
from core.agents import channel, hook_ingest, status_route
import children
from loop_wiring_harness import LH

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "loop-template"
RUN = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
NOW = 7_000_000.0

pytestmark = pytest.mark.timeout(300)


def adv(sentence="little_room", numbers=None, run=RUN) -> dict:
    numbers = numbers if numbers is not None else {"start": 0.5, "best_free": 0.51}
    return {"id": lr.advice_id(run, sentence, numbers), "sentence": sentence, "numbers": numbers,
            "moves": list(G.advice_moves(sentence, "little_room"))}


CEIL = [{"check": 1, "status": "ok", "score": 0.5, "item_mean": 0.5},
        {"check": 2, "status": "not_free", "score": None, "item_mean": None}]


def written(store: lg.Store, events) -> bytes:
    raw, seq, last = lg.to_append(store, events)
    lg.advance(store, events, seq, last)
    return raw


# --- the lineage lines -----------------------------------------------------------------------------------------------
def test_free_checks_and_advice_are_written_once_per_change_and_a_refold_writes_nothing_again():
    store = lg.Store()
    first = lg.plan_outer(store, RUN, "c" * 64, CEIL, [adv()], NOW)
    assert [e[0] for e in first] == ["ceiling.scored", "ceiling.scored", "advice.shown"]
    raw = written(store, first)
    assert lg.plan_outer(store, RUN, "c" * 64, CEIL, [adv()], NOW + 1) == []  # a poll writes nothing
    refolded = lg.fold(raw)
    assert lg.plan_outer(refolded, RUN, "c" * 64, CEIL, [adv()], NOW + 2) == []  # nor a restart
    changed = adv(numbers={"start": 0.5, "best_free": 0.52})  # new numbers: new advice
    again = lg.plan_outer(refolded, RUN, "c" * 64, CEIL, [changed], NOW + 3)
    assert [(e[0], e[2]["advice_id"]) for e in again] == [("advice.shown", changed["id"])]
    assert lg.outer_view(refolded, RUN)["advice"][0]["action"] is None


def test_the_lines_hold_numbers_and_fixed_labels_only():
    store = lg.Store()
    events = lg.plan_outer(store, RUN, "c" * 64, CEIL, [adv()], NOW)
    for _t, _at, data in events:
        assert "text" not in data and "name" not in data
        assert all(isinstance(v, (int, float, type(None))) or k in ("run_id", "pin_hash", "status", "advice_id",
                                                                      "sentence", "numbers", "moves")
                   for k, v in data.items())


@pytest.mark.parametrize("etype,data", [
    ("ceiling.scored", {"run_id": RUN, "pin_hash": "c" * 64, "check": 1, "status": "ok", "score": None, "item_mean": 0.5}),
    ("ceiling.scored", {"run_id": RUN, "pin_hash": "c" * 64, "check": 1, "status": "failed", "score": 0.5,
                        "item_mean": 0.5}),
    ("ceiling.scored", {"run_id": RUN, "pin_hash": "c" * 64, "check": 1, "status": "ok", "score": 0.5, "item_mean": 0.5,
                        "name": "copy"}),
    ("ceiling.scored", {"run_id": RUN, "pin_hash": "c" * 64, "check": 0, "status": "ok", "score": 0.5, "item_mean": 0.5}),
    ("advice.shown", {**{k: v for k, v in adv().items() if k != "id"}, "advice_id": "x" * 16, "run_id": RUN}),
    ("advice.shown", {"advice_id": "a" * 16, "run_id": RUN, "sentence": "try harder", "numbers": {}, "moves": ["stop"]}),
    ("advice.shown", {"advice_id": "a" * 16, "run_id": RUN, "sentence": "plateaued", "numbers": {"n": 2},
                      "moves": ["rewrite everything"]}),
    ("advice.shown", {"advice_id": "a" * 16, "run_id": RUN, "sentence": "plateaued", "numbers": {"words": "free text"},
                      "moves": ["stop"]}),
    ("advice.shown", {"advice_id": "a" * 16, "run_id": RUN, "sentence": "plateaued", "numbers": {"n": 2},
                      "moves": []}),
    ("next_action", {"advice_id": "a" * 16, "run_id": RUN, "action": "I rewrote the prompt"}),
    ("next_action", {"advice_id": "a" * 16, "run_id": RUN, "action": "stop"}),  # a move, not an action
    ("next_action", {"advice_id": "a" * 16, "run_id": RUN, "action": "stopped", "note": "x"}),
])
def test_a_line_of_the_wrong_shape_is_refused(etype, data):
    with pytest.raises(lg.LineageError):
        lg._check_event(etype, data, first=False)


def test_a_next_action_needs_its_own_runs_advice_recorded_before_it_and_only_one():
    store = lg.Store()
    a = adv()
    written(store, lg.plan_outer(store, RUN, "c" * 64, [], [a], NOW))
    for data in ({"advice_id": "f" * 16, "run_id": RUN, "action": "stopped"},  # unknown advice
                 {"advice_id": a["id"], "run_id": OTHER, "action": "stopped"}):  # another run's
        with pytest.raises(lg.LineageError):
            lg._apply_checked(store, "next_action", NOW, data)
    raw = written(store, [("next_action", NOW + 5, {"advice_id": a["id"], "run_id": RUN, "action": "changed_task"})])
    with pytest.raises(lg.LineageError):
        lg._apply_checked(store, "next_action", NOW, {"advice_id": a["id"], "run_id": RUN, "action": "stopped"})
    whole = lg.encode_events(store.events)[0]
    view = lg.outer_view(lg.fold(whole), RUN)["advice"]
    assert [(v["advice_id"], v["action"], v["action_at"]) for v in view] == [(a["id"], "changed_task", NOW + 5)]
    assert lg.outer_view(lg.fold(whole), OTHER) == {"ceilings": [], "advice": []}
    assert raw.endswith(bytes([10]))


def test_a_file_with_a_next_action_before_its_advice_or_twice_is_refused_whole():
    a = adv()
    shown = ("advice.shown", NOW, {"advice_id": a["id"], "run_id": RUN, "sentence": a["sentence"],
                                   "numbers": a["numbers"], "moves": a["moves"]})
    act = ("next_action", NOW + 1, {"advice_id": a["id"], "run_id": RUN, "action": "nothing"})
    scored = ("ceiling.scored", NOW, {"run_id": RUN, "pin_hash": "c" * 64, **CEIL[0]})
    for events in ([act, shown], [shown, act, act], [shown, shown], [scored, scored]):
        with pytest.raises(lg.LineageError):
            lg.fold(lg.encode_events(events)[0])
    assert lg.fold(lg.encode_events([shown, act])[0]).advice[a["id"]]["action"] == "nothing"


def test_compacting_the_entries_keeps_the_outer_lines():
    a = adv()
    entry = {"id": lg.version_id("1" * 40, "b" * 64), "commit": "1" * 40, "tree_hash": "b" * 64, "rules_id": "b" * 64,
             "made_from": None, "parent_id": None, "source": "run", "state": "rejected", "decision": "gate",
             "was_active": False, "edit": None, "first_seen": NOW}
    events = [("entry.created", NOW, entry), *lg.plan_outer(lg.Store(), RUN, "c" * 64, CEIL, [a], NOW),
              ("next_action", NOW + 1, {"advice_id": a["id"], "run_id": RUN, "action": "ran_again"})]
    store = lg.fold(lg.encode_events(events)[0])
    _archive, live = lg.compact(store, [entry["id"]], "0" * 16 + ".archive-1.jsonl", NOW + 2)
    after = lg.fold(live)
    assert entry["id"] not in after.entries
    assert lg.outer_view(after) == lg.outer_view(store)


# --- the wiring on a toy loop ------------------------------------------------------------------------------------------
def toy_items(ops):
    return [json.dumps({"a": 6 + i, "op": op, "b": 3}) + "\n" for i, op in enumerate(ops)]


@pytest.fixture
def outer(tmp_path):
    """A toy loop with two free checks whose check items are all `mul` (no rule yet, so the starting version and the
    `add_only` check both score 0: little room), run until its setup is done."""
    spec = json.loads((TEMPLATE / "loop.json").read_text(encoding="utf-8"))
    files = {"loop.json": json.dumps({**spec, "ceiling_checks": ["add_only", "first_number"]}),
             **{f"data/dev/q0{i + 1}.json": t for i, t in enumerate(toy_items(["mul"] * 4))}}
    h = LH(tmp_path, loop_files=files)
    run_id = h.start_loop(iterations=1, plateau=2)
    run = h.run(run_id)
    h.drive(run_id, until=lambda: run.runner.s["phase"] != "setup" and run.runner.s["noise"] is not None
            and run.runner.s["work"] is None or run.stopped(), ticks=400)
    return h, run_id


def eval_argvs(h: LH) -> list[list[str]]:
    return [s["argv"] for s in h.jobs.spawned if any(str(a).endswith("eval.py") for a in s["argv"])]


def test_on_a_toy_loop_the_free_checks_run_first_free_and_show_next_to_the_start(outer):
    h, run_id = outer
    argvs = eval_argvs(h)
    ceilings = [a[a.index("--ceiling") + 1] for a in argvs if "--ceiling" in a]
    assert ceilings == ["add_only", "first_number"]
    assert all("--ceiling" in a for a in argvs[:2]) and "--ceiling" not in argvs[2]  # before any paid step
    run = h.run(run_id)
    assert run.runner.s["ceilings"] == [{"check": 1, "status": "ok", "score": 0.0, "item_mean": 0.0},
                                        {"check": 2, "status": "ok", "score": 0.0, "item_mean": 0.0}]
    detail = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert [(r["check"], r["name"], r["status"]) for r in detail["chart"]["ceilings"]] == [
        (1, "add_only", "ok"), (2, "first_number", "ok")]
    sentences = [a["sentence"] for a in detail["story"]["advice"]]
    assert "little_room" in sentences
    assert detail["outer"]["recorded"] is True
    assert {a["advice_id"] for a in detail["outer"]["advice"]} == {a["id"] for a in detail["story"]["advice"]}
    assert detail["chart"]["band"] in ("rough", "full")
    scores = [e["source"]["native_id"] for e in h.events if e["type"] == "eval.score"]
    assert scores and not any(".setup.free" in n or "setup-free" in n for n in scores)  # no version's score


@pytest.mark.parametrize("privacy", ["semi", "full"])
def test_a_free_checks_name_is_served_at_privacy_off_only_and_never_written(outer, privacy):
    h, run_id = outer
    detail = h.wiring.detail({"run_id": run_id, "privacy": privacy})
    assert [r["name"] for r in detail["chart"]["ceilings"]] == [None, None]
    text = json.dumps(detail)
    assert "add_only" not in text and "first_number" not in text
    lineage_file = h.wiring._lineage_path(h.repo_id)
    raw = Path(lineage_file).read_bytes()
    assert b"add_only" not in raw and b"first_number" not in raw and b"ceiling.scored" in raw
    assert b"Little room" not in raw  # the sentence key only, never the text
    for feed in detail["feed"]:
        assert "add_only" not in feed["text"]
    answer = h.wiring.lineage({"repo": h.repo_id, "privacy": privacy})
    assert "add_only" not in json.dumps(answer) and answer["outer"]["ceilings"]


def test_what_i_did_next_is_recorded_once_from_the_fixed_list_and_linked_to_its_advice(outer):
    h, run_id = outer
    detail = h.wiring.detail({"run_id": run_id, "privacy": "semi"})
    target = detail["story"]["advice"][0]["id"]
    body = {"run_id": run_id, "advice_id": target}
    for bad, code in (({**body, "action": "I changed the prompt"}, 400), ({**body, "action": "stop"}, 400),
                      ({**body, "action": None}, 400), ({**body, "action": "stopped", "note": "x"}, 400),
                      ({"run_id": run_id, "advice_id": "nope", "action": "stopped"}, 400),
                      ({"run_id": run_id, "advice_id": "f" * 16, "action": "stopped"}, 404)):
        with pytest.raises(Exception) as refused:
            h.wiring.next_action(bad)
        assert getattr(refused.value, "status", None) == code, bad
    assert h.wiring.next_action({**body, "action": "changed_task"}) == {"ok": True, "run_id": run_id,
                                                                        "advice_id": target, "action": "changed_task"}
    with pytest.raises(Exception) as twice:
        h.wiring.next_action({**body, "action": "stopped"})
    assert (getattr(twice.value, "status", None), getattr(twice.value, "error", None)) == (409, "already recorded")
    recorded = {a["advice_id"]: a for a in h.wiring.detail({"run_id": run_id, "privacy": "full"})["outer"]["advice"]}
    assert recorded[target]["action"] == "changed_task" and recorded[target]["action_at"] is not None
    h.wiring._lineage.pop(h.repo_id, None)  # read back from the file (a restart)
    again = {a["advice_id"]: a for a in h.wiring.detail({"run_id": run_id, "privacy": "off"})["outer"]["advice"]}
    assert again[target]["action"] == "changed_task"
    raw = Path(h.wiring._lineage_path(h.repo_id)).read_bytes()
    assert raw.count(b'"type":"next_action"') == 1


def test_a_free_check_name_the_grader_does_not_know_fails_the_check_not_the_run(tmp_path):
    spec = json.loads((TEMPLATE / "loop.json").read_text(encoding="utf-8"))
    h = LH(tmp_path, loop_files={"loop.json": json.dumps({**spec, "ceiling_checks": ["not_a_check"]})})
    run_id = h.start_loop(iterations=1, plateau=2)
    run = h.run(run_id)
    h.drive(run_id, until=lambda: bool(run.runner.s["ceilings"]) or run.stopped(), ticks=200)
    assert run.runner.s["ceilings"] == [{"check": 1, "status": "failed", "score": None, "item_mean": None}]
    assert run.runner.s["crashes"] == 0 and not run.stopped()


# --- every agent path refuses a next action ---------------------------------------------------------------------------
@pytest.mark.parametrize("extra", [{"action": "stopped"}, {"advice_id": "a" * 16}, {"next_action": "stopped"},
                                   {"advice_id": "a" * 16, "action": "changed_task", "run_id": RUN}])
def test_a_launch_request_naming_a_next_action_is_refused(tmp_path, extra):
    h = LH(tmp_path)
    assert not set(extra) <= launcher.REQUEST_KEYS
    status, body = h.launcher.request_launch({"template": "loop-run", "repo": "loop", **extra})
    assert (status, body) == (400, {"error": "bad request"})


def test_no_hook_event_or_agent_event_type_can_carry_a_next_action():
    for kind in ("next_action", "advice.shown", "ceiling.scored"):
        assert kind not in schema.EVENT_TYPES
        with pytest.raises(schema.SchemaError):
            schema.build_event(kind, agent_kind="claude-code", native_key="x:1", ts="2026-11-29T12:00:00.000Z",
                               observed_ts="2026-11-29T12:00:00.000Z", run_id=RUN, data={"action": "stopped"},
                               source_kind="claude.hook", adapter_version="1.0.0")
    allowed = set(hook_ingest.COMMON) | {f for fields in hook_ingest.FIELDS.values() for f in fields}
    assert not allowed & {"advice_id", "action", "next_action"}
    assert status_route.parse_body({"request_ids": [], "advice_id": "a" * 16, "action": "stopped"}) is None


def test_the_next_action_route_is_an_app_route_and_only_the_loop_wiring_writes_the_line():
    app = channel.AppPrincipal(b"k" * 32)
    routes = {r.path: r for r in collector.loop_routes(object(), app)}
    route = routes["/launch/loops/next-action"]
    assert route.principal is app and not route.path.startswith("/ingest")
    assert collector.LOOP_ROUTES["next-action"] == "next_action"
    # no other collector route names it (the /ingest routes are the agents' only way in; desk commands don't exist yet)
    source = (ROOT / "core" / "agents" / "collector.py").read_text(encoding="utf-8")
    assert source.count("next_action") == 1 and source.count("next-action") == 1
    writers = []
    for path in (ROOT / "core").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Tuple) and node.elts and isinstance(node.elts[0], ast.Constant) \
                    and node.elts[0].value == "next_action":
                writers.append(path.name)
    assert writers == ["loop_wiring.py"]


def test_the_api_forwards_exactly_the_three_keys_and_shapes_the_answer():
    good = {"run_id": RUN, "advice_id": "a" * 16, "action": "stopped"}
    assert api.loop_request("next_action", good) == good
    for bad in ({**good, "note": "x"}, {k: v for k, v in good.items() if k != "action"}, {**good, "run_id": "../x"},
                {**good, "advice_id": "A" * 16}, {**good, "action": 3}, []):
        assert api.loop_request("next_action", bad) is None, bad
    status, body = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, **good, "planted": "x"}), "next_action")
    assert (status, body) == (200, {"ok": True, **good})
    status, _body = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, **good, "action": "free words"}),
                                   "next_action")
    assert status == 502


# --- the template: weighted error costs and the free checks -------------------------------------------------------------
def template_task():
    spec = importlib.util.spec_from_file_location("d4_template_task", TEMPLATE / "immutable" / "task.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_example_graders_error_cost_uses_the_weight_table():
    task = template_task()
    costs = task.load_costs()
    assert costs == {"close": 0.5, "wrong": 1.0, "no_number": 2.0}
    items = [{"a": 2, "b": 3, "op": "add"}, {"a": 2, "b": 3, "op": "mul"}, {"a": 9, "b": 3, "op": "sub"},
             {"a": 1, "b": 1, "op": "add"}]
    answers = ["5", "7", "99", "two"]  # right, close (off by one), wrong, not a number
    results = [(f"k{i}", it, *task.score(it, ans)) for i, (it, ans) in enumerate(zip(items, answers))]
    assert task.summarize(results, costs)["metrics"]["error_cost"] == pytest.approx((0 + 0.5 + 1.0 + 2.0) / 4)
    doubled = {k: v * 2 for k, v in costs.items()}
    assert task.summarize(results, doubled)["metrics"]["error_cost"] == pytest.approx(2 * 3.5 / 4)  # the weights count
    assert "error_cost" not in task.summarize(results)["metrics"]


@pytest.mark.parametrize("doc", [{"close": 0.5, "wrong": 1.0}, {"close": 0.5, "wrong": 1.0, "no_number": -1},
                                 {"close": 0.5, "wrong": 1.0, "no_number": True}, [0.5, 1.0, 2.0],
                                 {"close": 0.5, "wrong": 1.0, "no_number": 2.0, "other": 1}])
def test_a_weight_table_that_is_not_one_cost_per_mistake_is_refused(tmp_path, doc):
    task = template_task()
    path = tmp_path / "costs.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(task.TaskError):
        task.load_costs(path)


def test_the_free_checks_answer_without_a_model():
    task = template_task()
    assert task.ceiling_answer("add_only", {"a": 2, "b": 3, "op": "add"}) == "5"
    assert task.ceiling_answer("add_only", {"a": 2, "b": 3, "op": "mul"}) == "0"
    assert task.ceiling_answer("first_number", {"a": 2, "b": 3, "op": "mul"}) == "2"
    with pytest.raises(task.TaskError):
        task.ceiling_answer("copy", {"a": 2, "b": 3, "op": "add"})


def test_eval_py_with_a_free_check_writes_one_free_run_and_refuses_other_splits(tmp_path):
    loop = tmp_path / "loop"
    shutil.copytree(TEMPLATE, loop)
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "out.json"
    argv = [sys.executable, "-I", str(loop / "immutable" / "eval.py"), "--harness", str(loop / "harness"),
            "--split", "dev", "--out", str(out), "--ceiling", "add_only", "--data", str(loop / "data")]
    env = {"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
    done = children.run(argv, cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-500:]
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["model_calls"] == 0 and doc["cost_usd"] == 0 and len(doc["runs"]) == 1
    assert set(doc["runs"][0]["metrics"]) == {"accuracy", "error_cost"}
    for extra in (["--split", "train"], ["--repeat", "3"]):
        bad = argv[:]
        if extra[0] == "--split":
            bad[bad.index("--split") + 1] = "train"
        else:
            bad += extra
        assert children.run(bad, cwd=work, env=env, capture_output=True, text=True, timeout=120).returncode != 0


# --- the demo server's outer-loop fixture (the e2e's) ------------------------------------------------------------------
def test_the_demo_serves_the_outer_fixture_and_records_one_next_action_per_advice():
    import copy
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from test_demo_loops_c6 import Clock, signed
    from tools import demo_loops as dl
    assert dl.NEXT_ACTIONS == G.NEXT_ACTIONS  # the demo's copy is the fixed list
    fixtures = dl.load_fixtures()
    rid = next(r for r, e in fixtures["loops"].items() if e["key"] == "outer")
    app = FastAPI()
    dl.add_loop_routes(app, dl.DemoLoops(copy.deepcopy(fixtures), clock=Clock(1_800_000_000.0)))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        detail = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
        assert [a["sentence"] for a in detail["story"]["advice"]] == ["little_room"]
        assert [c["status"] for c in detail["chart"]["ceilings"]] == ["ok", "ok"]
        assert detail["chart"]["band"] == "rough" and detail["gain"]["caveat"] == "rough, from 3 re-runs"
        advice_id = detail["story"]["advice"][0]["id"]
        assert detail["outer"]["advice"][0]["action"] is None
        path = "/api/agents/loops/next-action"
        assert signed(client, "POST", path, {"run_id": rid, "advice_id": advice_id, "action": "free words"}
                      ).status_code == 400
        ok = signed(client, "POST", path, {"run_id": rid, "advice_id": advice_id, "action": "changed_task"})
        assert ok.status_code == 200 and ok.verified
        assert signed(client, "POST", path, {"run_id": rid, "advice_id": advice_id, "action": "stopped"}
                      ).status_code == 409
        again = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
        assert again["outer"]["advice"][0]["action"] == "changed_task"
        assert client.post("/api/demo/loops/reset").json() == {"ok": True}
        after = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
        assert after["outer"]["advice"][0]["action"] is None
