"""A6 add-on: Antigravity's model, assumed by run class or mapped from the tier a parent's invoke_subagent call states.

Precedence: a real model id -> a stated tier (estimated-tier:<ver>) -> the run-class assumption (estimated-assumed:<ver>).
Run class (orchestrator / solo / subagent) is decided at READ time from the run links."""

import json
from datetime import datetime, timezone

import agents_antigravity_fixtures as ag
import pytest

from core.agents import prices, schema
from core.agents.adapters import antigravity as agm
from core.agents.adapters.antigravity import AntigravitySummariesAdapter, AntigravityTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

NOW = datetime(2026, 11, 16, 10, 5, tzinfo=timezone.utc)
TS = "2026-11-16T10:00:00.000Z"
VER = prices.default_table().table_version
USE = {"model": "other", "input": 100_000, "output": 0, "cache_read": 0, "cache_write": 0, "cost_basis": "unknown",
       "billing": "api"}
PRO, FLASH, LITE = "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3.5-flash-lite"
INPUT_PRICE = {PRO: 0.2, FLASH: 0.075, LITE: 0.03, "gemini-4-carbon": 0.2}  # $ per 100 k input tokens on 2026-11-16 (under the 200 k tier)


@pytest.fixture(autouse=True)
def clean_stats():
    prices.PRICING_STATS.clear()
    prices.BILLING_STATS.clear()


def priced(run_class, chain=(), settings=None, data=USE):
    return prices.price_usage_in_context(data, TS, kind="antigravity", run_class=run_class, chain=chain, settings=settings)


def settings_with(assumed):
    return prices.BillingSettings(dict(prices.DEFAULT_BILLING), "file", prices.validate_assumed(assumed))


# --- the run-class assumption and the defaults ------------------------------------------------------------------------------
def test_no_setting_uses_the_users_defaults():
    assert priced("orchestrator") == prices.Price(pytest.approx(INPUT_PRICE[PRO]), f"estimated-assumed:{VER}")
    assert priced("solo") == prices.Price(pytest.approx(INPUT_PRICE[FLASH]), f"estimated-assumed:{VER}")
    assert priced("subagent", ({"subagent_type": "research"}, {})) == \
        prices.Price(pytest.approx(INPUT_PRICE[FLASH]), f"estimated-assumed:{VER}")  # research is NOT mapped to Pro
    assert prices.DEFAULT_ASSUMED["antigravity"]["by_role"] == {}
    assert priced(None).cost_usd is None and priced("nonsense").cost_usd is None  # no context: unknown, no guess


@pytest.mark.parametrize("tier, model", [("pro", PRO), ("flash", FLASH), ("flash_lite", LITE)])
def test_each_stated_tier_maps_to_its_model(tier, model):
    price = priced("subagent", ({"model_tier": tier}, {}))
    assert price == prices.Price(pytest.approx(INPUT_PRICE[model]), f"estimated-tier:{VER}")
    assert schema.COST_BASIS_RX.fullmatch(price.cost_basis)


def test_inherit_walks_up_two_levels():
    child, mid, root = {"model_tier": "inherit"}, {"model_tier": "inherit"}, {}
    # inherit -> inherit -> the top level, which spawned subagents: the orchestrator assumption
    assert priced("subagent", (child, mid, root)) == prices.Price(pytest.approx(INPUT_PRICE[PRO]), f"estimated-assumed:{VER}")
    # inherit -> inherit -> a subagent that states flash_lite
    chain = (child, mid, {"model_tier": "flash_lite"}, root)
    assert priced("subagent", chain) == prices.Price(pytest.approx(INPUT_PRICE[LITE]), f"estimated-tier:{VER}")
    # inherit -> a subagent with no stated tier: its own role, else the subagent default
    assert priced("subagent", (child, {"subagent_type": "self"}, root)).cost_basis == f"estimated-assumed:{VER}"


def test_the_precedence_real_then_tier_then_role_then_default():
    real = dict(USE, model="gemini-4-carbon")
    assert priced("subagent", ({"model_tier": "pro"}, {}), data=real) == \
        prices.Price(pytest.approx(INPUT_PRICE["gemini-4-carbon"]), f"estimated:{VER}")  # a real model always wins
    s = settings_with({"antigravity": {"by_role": {"research": PRO}, "subagent_default": LITE}})
    assert priced("subagent", ({"model_tier": "flash", "subagent_type": "research"}, {}), s).cost_basis == \
        f"estimated-tier:{VER}"  # a stated tier beats the role
    assert priced("subagent", ({"subagent_type": "research"}, {}), s).cost_usd == pytest.approx(INPUT_PRICE[PRO])
    assert priced("subagent", ({"subagent_type": "self"}, {}), s).cost_usd == pytest.approx(INPUT_PRICE[LITE])
    assert priced("subagent", ({"model_tier": "other"}, {}), s).cost_usd == pytest.approx(INPUT_PRICE[LITE])


def test_claude_and_non_other_models_are_untouched():
    claude = {"model": "claude-opus-5-5", "input": 10, "output": 0, "cache_read": 0, "cache_write": 0}
    assert prices.price_usage_in_context(claude, TS, kind="claude-code", run_class="solo") == \
        prices.price_usage(claude, TS, kind="claude-code")
    assert prices.price_usage_in_context({**claude, "model": "other"}, TS, kind="claude-code", run_class="solo").cost_usd \
        is None


@pytest.mark.parametrize("key, value, run_class, chain, model", [
    ("orchestrator", LITE, "orchestrator", (), LITE),
    ("solo", PRO, "solo", (), PRO),
    ("subagent_default", PRO, "subagent", ({}, {}), PRO),
    ("by_role", {"image-generator": LITE}, "subagent", ({"subagent_type": "image-generator"}, {}), LITE),
    ("tiers", {"flash": "gemini-3.7-flash"}, "subagent", ({"model_tier": "flash"}, {}), "gemini-3.7-flash"),
])
def test_each_setting_can_be_overridden(key, value, run_class, chain, model):
    s = settings_with({"antigravity": {key: value}})
    assert prices.assumed_model(run_class, chain, s)[0] == model
    assert prices.BILLING_STATS["assumed_invalid"] == 0


@pytest.mark.parametrize("assumed", [
    {"antigravity": {"orchestrator": "gemini-9-imaginary"}},
    {"antigravity": {"solo": 5}},
    {"antigravity": {"by_role": {"not-a-type": PRO}}},
    {"antigravity": {"by_role": {"research": "gpt-5"}}},
    {"antigravity": {"tiers": {"ultra": PRO}}},
    {"antigravity": {"unknown_key": PRO}},
    {"codex": {}},
    "not an object",
])
def test_an_invalid_entry_is_dropped_and_counted_and_the_default_stays(assumed):
    s = settings_with(assumed)
    assert s.assumed == prices.DEFAULT_ASSUMED and prices.BILLING_STATS["assumed_invalid"] == 1


def test_billing_json_with_assumed_models_loads_and_a_bad_entry_keeps_the_rest(tmp_path):
    path = tmp_path / "billing.json"
    path.write_text(json.dumps({"version": 1, "billing": {"antigravity": "api"}, "assumed_models": {"antigravity": {
        "solo": PRO, "orchestrator": "made-up-model"}}}), encoding="utf-8")
    s = prices.load_billing(path)
    assert s.status == "file" and s.assumed["antigravity"]["solo"] == PRO
    assert s.assumed["antigravity"]["orchestrator"] == PRO and prices.BILLING_STATS["assumed_invalid"] == 1
    path.write_text(json.dumps({"version": 1, "billing": {}, "extra": 1}), encoding="utf-8")
    assert prices.load_billing(path).status == "invalid"  # other unknown top-level keys still invalidate the file


def test_a_subagent_with_no_parent_link_is_counted_and_priced_as_the_subagent_default():
    price = priced("solo", ({"subagent_type": "research", "model_tier": "inherit"},))
    assert price.cost_usd == pytest.approx(INPUT_PRICE[FLASH]) and price.cost_basis == f"estimated-assumed:{VER}"
    assert prices.PRICING_STATS["subagent_without_parent"] == 1


# --- through the adapter: the allowlist, the matching, the read-time run class -------------------------------------------
def ingest_all(root, store):
    salt = Salt.fixed()
    t = AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW)
    s = AntigravitySummariesAdapter(root, salt, clock=lambda: NOW)
    for _ in range(2):  # a second poll, as the collector would: nothing new
        ingest_once(t, store)
        ingest_once(s, store)
    return t


def priced_runs(store):
    events = list(store.iter_events())
    contexts = prices.antigravity_contexts(events)
    out = {}
    for e in events:
        if e["type"] == "usage":
            run_class, chain = contexts[e["run_id"]]
            out.setdefault(e["run_id"], []).append(prices.price_usage_in_context(
                e["data"], e["ts"], kind="antigravity", run_class=run_class, chain=chain))
    return contexts, out


def test_only_model_and_typename_are_kept_from_invoke_subagent(tmp_path):
    root = tmp_path / "ag"
    secret = "AKIA" + "Z" * 16
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), tool_calls=[
        ag.invoke("pro", "research", role="CANARY Role " + secret, Extra="CANARY extra", Subagents=["CANARY nested"])])])
    ag.write_steps(root, ag.CONV2, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), second=20)])
    ag.write_subagent(root, ag.CONV1, ag.CONV2, type_name="research", spawn=0)
    with Store(":memory:", Salt.fixed()) as store:
        t = ingest_all(root, store)
        text = "\n".join(b for (b,) in store._conn.execute("SELECT body FROM events")) + \
            "\n".join(x for (x,) in store._conn.execute("SELECT extra FROM cursors"))
        started = [e["data"] for e in store.iter_events() if e["type"] == "run.started"
                   and e["run_id"] == agm.run_id_of(ag.CONV2)]
    for marker in ag.MARKERS + (secret, "Role", "Prompt", "Workspace"):
        assert marker not in text, marker
    assert started[0]["model_tier"] == "pro" and started[0]["subagent_type"] == "research"
    assert t.stats.spawn_calls == 1 and t.stats.tier_matched == 1


@pytest.mark.parametrize("model, type_name, tier, kind", [
    ("ultra-mega", "research", "other", "research"), ("pro", "CANARY-type", "pro", "other"), (5, "self", "other", "self"),
])
def test_an_odd_model_or_type_becomes_other_and_is_counted(tmp_path, model, type_name, tier, kind):
    root = tmp_path / "ag"
    call = {"name": "invoke_subagent", "args": {"Model": json.dumps(model), "TypeName": json.dumps(type_name)}}
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), tool_calls=[call])])
    ag.write_steps(root, ag.CONV2, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), second=20)])
    ag.write_subagent(root, ag.CONV1, ag.CONV2, type_name="research", spawn=0)
    with Store(":memory:", Salt.fixed()) as store:
        t = ingest_all(root, store)
        calls = next(iter(json.loads(x) for (x,) in store._conn.execute("SELECT extra FROM cursors") if "spawns" in x))
    assert calls["spawns"]["0"]["0"][:2] == [kind, tier]
    assert t.sanitizer.other_by_field["model_tier" if tier == "other" else "subagent_type"] >= 1
    assert "CANARY" not in json.dumps(calls)


def _family(root, calls_at_step, children):
    """CONV1 spawns children [(conv, type, spawnStepIndex)] with the given calls at step 0."""
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), tool_calls=calls_at_step)])
    for n, (conv, type_name, spawn) in enumerate(children):
        ag.write_steps(root, conv, [ag.step(0, "PLANNER_RESPONSE", tokens=(100_000, 0, 0), second=20 + n)])
        ag.write_subagent(root, ag.CONV1, conv, type_name=type_name, spawn=spawn)


def test_several_calls_at_one_step_match_by_type_else_are_ambiguous(tmp_path):
    root = tmp_path / "ag"
    _family(root, [ag.invoke("pro", "research"), ag.invoke("flash", "self"), ag.invoke("flash_lite", "self")],
            [(ag.CONV2, "research", 0), (ag.CONV3, "self", 0)])
    with Store(":memory:", Salt.fixed()) as store:
        t = ingest_all(root, store)
        _, runs = priced_runs(store)
    assert runs[agm.run_id_of(ag.CONV2)][0].cost_basis == f"estimated-tier:{VER}"  # the only research call: pro
    assert runs[agm.run_id_of(ag.CONV2)][0].cost_usd == pytest.approx(INPUT_PRICE[PRO])
    assert runs[agm.run_id_of(ag.CONV3)][0].cost_basis == f"estimated-assumed:{VER}"  # two self calls disagree
    assert (t.stats.tier_matched, t.stats.tier_ambiguous) == (1, 1)


def test_one_tier_for_every_call_at_the_step_needs_no_type(tmp_path):
    root = tmp_path / "ag"
    _family(root, [ag.invoke("flash_lite", "research"), ag.invoke("flash_lite", "self")],
            [(ag.CONV2, "image-generator", 0), (ag.CONV3, "self", 0)])
    with Store(":memory:", Salt.fixed()) as store:
        t = ingest_all(root, store)
        _, runs = priced_runs(store)
    assert t.stats.tier_matched == 2
    assert all(p[0].cost_usd == pytest.approx(INPUT_PRICE[LITE]) for r, p in runs.items() if r != agm.run_id_of(ag.CONV1))


def test_an_unmatched_child_and_a_call_without_model_fall_back_to_the_assumption(tmp_path):
    root = tmp_path / "ag"
    _family(root, [ag.invoke(None, "research")], [(ag.CONV2, "research", 0), (ag.CONV3, "self", 7)])  # step 7: no call
    with Store(":memory:", Salt.fixed()) as store:
        t = ingest_all(root, store)
        _, runs = priced_runs(store)
    assert (t.stats.tier_absent, t.stats.tier_unmatched, t.stats.tier_matched) == (1, 1, 0)
    for conv in (ag.CONV2, ag.CONV3):
        price = runs[agm.run_id_of(conv)][0]
        assert price.cost_basis == f"estimated-assumed:{VER}" and price.cost_usd == pytest.approx(INPUT_PRICE[FLASH])


def test_the_tier_arrives_even_when_the_child_is_read_before_its_parent(tmp_path):
    root = tmp_path / "ag"  # CONV1 sorts first; make the CHILD the lower id so its transcript is read first
    parent, child = ag.CONV2, ag.CONV1
    ag.write_steps(root, parent, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), tool_calls=[ag.invoke("pro")])])
    ag.write_steps(root, child, [ag.step(0, "PLANNER_RESPONSE", tokens=(100_000, 0, 0), second=30)])
    ag.write_subagent(root, parent, child, type_name="research", spawn=0)
    with Store(":memory:", Salt.fixed()) as store:
        ingest_all(root, store)
        _, runs = priced_runs(store)
    assert runs[agm.run_id_of(child)][0] == prices.Price(pytest.approx(INPUT_PRICE[PRO]), f"estimated-tier:{VER}")


def test_a_solo_conversation_re_prices_as_an_orchestrator_after_a_late_subagent(tmp_path):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(100_000, 0, 0))])
    with Store(":memory:", Salt.fixed()) as store:
        ingest_all(root, store)
        contexts, runs = priced_runs(store)
        assert contexts[agm.run_id_of(ag.CONV1)][0] == "solo"
        assert runs[agm.run_id_of(ag.CONV1)][0].cost_usd == pytest.approx(INPUT_PRICE[FLASH])
        # later: CONV1 spawns its first subagent
        ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(100_000, 0, 0)),
                                        ag.step(1, "PLANNER_RESPONSE", tool_calls=[ag.invoke("flash")])])
        ag.write_steps(root, ag.CONV2, [ag.step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), second=20)])
        ag.write_subagent(root, ag.CONV1, ag.CONV2, type_name="research", spawn=1)
        ingest_all(root, store)
        contexts, runs = priced_runs(store)
    assert contexts[agm.run_id_of(ag.CONV1)][0] == "orchestrator"
    assert runs[agm.run_id_of(ag.CONV1)][0] == prices.Price(pytest.approx(INPUT_PRICE[PRO]), f"estimated-assumed:{VER}")


def test_contexts_follow_the_links_and_survive_a_forged_cycle():
    def ev(run, parent=None, etype="usage", data=None):
        return {"type": etype, "run_id": run, "parent_run_id": parent, "agent": {"kind": "antigravity"}, "data": data or {}}
    events = [ev("a", etype="run.started"), ev("b", "a", "run.started", {"model_tier": "inherit"}), ev("c", "b"),
              ev("x", "y"), ev("y", "x"), ev("z", data={"model": "other"})]
    contexts = prices.antigravity_contexts(events)
    assert contexts["a"][0] == "orchestrator" and contexts["z"][0] == "solo"
    assert contexts["c"][0] == "subagent" and len(contexts["c"][1]) == 3 and contexts["c"][1][1] == {"model_tier": "inherit"}
    assert len(contexts["x"][1]) == 2  # a forged cycle ends, it does not loop


@pytest.mark.parametrize("basis", ["estimated-assumed", "estimated-tier", "estimated"])
def test_every_cost_basis_field_accepts_the_new_labels(basis):
    label = f"{basis}:{VER}"
    fields = [f for f in schema.DATA_FIELDS.values() if "cost_basis" in f]
    assert fields and all(f["cost_basis"].arg.fullmatch(label) for f in fields)
    assert not schema.COST_BASIS_RX.fullmatch(f"estimated-guess:{VER}")


def test_image_generator_text_is_priced_normally_and_shown_as_a_text_only_subset():
    from tools import agents_dry_run as dr

    def ev(run, etype, parent=None, data=None):
        return {"type": etype, "run_id": run, "parent_run_id": parent, "ts": TS, "agent": {"kind": "antigravity"},
                "data": data or {}}
    use = dict(USE, input=100_000)
    events = [ev("top", "run.started"), ev("top", "usage", data=use),
              ev("img", "run.started", "top", {"subagent_type": "image-generator", "model_tier": "flash"}),
              ev("img", "usage", "top", use),
              ev("res", "run.started", "top", {"subagent_type": "research"}), ev("res", "usage", "top", use)]
    contexts = prices.antigravity_contexts(events)
    img = priced(*contexts["img"], data=use)  # like any subagent: its stated tier, not unknown
    assert img == prices.Price(pytest.approx(INPUT_PRICE[FLASH]), f"estimated-tier:{VER}")
    totals = dr.priced_totals(events)
    sub = totals[dr.IMAGE_GENERATOR_LABEL]
    assert "subset" in dr.IMAGE_GENERATOR_LABEL and "images" in dr.IMAGE_GENERATOR_LABEL
    assert (sub["requests"], sub["input"], sub["unknown"]) == (1, 100_000, 0)
    assert sub["cost_usd"] == pytest.approx(INPUT_PRICE[FLASH])
    # a subset: the per-model rows still hold all three requests
    assert sum(r["requests"] for label, r in totals.items() if label != dr.IMAGE_GENERATOR_LABEL) == 3
