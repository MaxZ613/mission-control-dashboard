"""Stage 3 A3 follow-up: A6's pricing hooked into the agents API, with the REAL core.agents.prices module and prices.json.

Claude usage is priced by price_usage; Antigravity usage by price_usage_in_context in its run's (run_class, chain) from
antigravity_contexts, recomputed when the links change (a solo run turns orchestrator when its first subagent appears).
Labels follow the weakest priced basis. A8: billed images (generate_image) are usage events of their own, priced per image
and counted in the totals; the cost note says how many ("incl. 2 images").

Synthetic stores only (tools/demo_agents.py builders in tmp_path); billing.json is a file in tmp_path or absent.
"""

import json
import random
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.agents import api, prices
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)
TABLE = json.loads(prices.DEFAULT_TABLE.read_text(encoding="utf-8"))
AG = "antigravity"


def at(minutes):
    return to_ts(NOW - timedelta(minutes=minutes))


def ag_started(run, minutes=60, *, parent=None, **extra):
    return da.started(run, at(minutes), kind=AG, model=None, parent=parent, link="subagent" if parent else None,
                      extra=extra or None)


def ag_usage(run, n, minutes=30, *, parent=None, tokens=(2000, 600, 20000, 0)):
    return da.usage(run, at(minutes), n, kind=AG, model="other", tokens=tokens, parent=parent, billing="api")


def make(tmp_path, events, name="events.sqlite3"):
    store = Store(tmp_path / name, Salt.fixed())
    store.append(events)
    return store


def view_for(path, tmp_path, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    return api.AgentsView(path, **api.a6_pricing(billing_path=tmp_path / "billing.json"), **kw)


def cost(view, kind, window="today", level="off"):
    return api.usage(view, level, NOW)["windows"][window]["kinds"][kind]["cost"]


def records(view, run):
    return [u for u in view.state().usage if u.run_id == run]


def table_price(model, tokens, kind):
    """The dollar figure straight from prices.json (single-period, single-tier models), computed here independently."""
    tier = TABLE["models"][model][0]["tiers"][0]
    inp, out, read, write = tokens
    write_key = "cache_write" if "cache_write" in tier else "cache_write_5m"
    total = (Decimal(inp) * Decimal(str(tier["input"])) + Decimal(out) * Decimal(str(tier["output"]))
             + Decimal(read) * Decimal(str(tier["cache_read"])) + Decimal(write) * Decimal(str(tier.get(write_key, 0))))
    return float(total / Decimal(TABLE["per_tokens"]))


# --- Claude ------------------------------------------------------------------------------------------------------------------
def test_a_claude_opus_request_costs_exactly_what_prices_json_says(tmp_path):
    run = da.run_id("claude-code", 1)
    store = make(tmp_path, [da.started(run, at(60), model="claude-opus-5-5"),
                            da.usage(run, at(30), 1, model="claude-opus-5-5", tokens=(1000, 500, 20000, 2000))])
    c = cost(view_for(store.path, tmp_path), "claude-code")
    # 1000 x $4 + 500 x $20 + 20 000 x $0.20 + 2000 x $5 (5-minute cache write), per 1M tokens
    assert c["usd"] == pytest.approx(0.028, abs=1e-12) == table_price("claude-opus-5-5", (1000, 500, 20000, 2000), "c")
    assert c["complete"] and c["basis"].startswith("estimated:") and c["label"] == "estimate (subscription)"
    assert c["note"] is None
    store.close()


def test_an_unknown_model_is_a_dash(tmp_path):
    run = da.run_id("claude-code", 2)
    store = make(tmp_path, [da.started(run, at(60), model="claude-opus-4-1"),
                            da.usage(run, at(30), 1, model="claude-opus-4-1")])
    c = cost(view_for(store.path, tmp_path), "claude-code")
    assert c["usd"] is None and c["basis"] == "unknown" and c["label"] == api.NO_PRICE_LABEL == "—"
    store.close()


# --- Antigravity in context ----------------------------------------------------------------------------------------------------
def test_a_solo_run_is_priced_as_the_solo_assumption(tmp_path):
    solo = da.run_id(AG, 10)
    store = make(tmp_path, [ag_started(solo), ag_usage(solo, 1)])
    view = view_for(store.path, tmp_path)
    c = cost(view, AG)
    assert c["basis"].startswith("estimated-assumed:") and c["label"] == "estimate (assumed model)"
    assert c["usd"] == pytest.approx(table_price("gemini-3.8-flash", (2000, 600, 20000, 0), AG))
    store.close()


def test_an_orchestrator_and_a_tier_mapped_subagent_each_get_their_basis_and_the_total_the_weakest(tmp_path):
    orch, sub = da.run_id(AG, 20), da.run_id(AG, 20, "sub1")
    store = make(tmp_path, [ag_started(orch), ag_started(sub, 50, parent=orch, subagent_type="research", model_tier="flash"),
                            ag_usage(orch, 1), ag_usage(sub, 2, parent=orch)])
    view = view_for(store.path, tmp_path)
    c = cost(view, AG)
    (o,), (s,) = records(view, orch), records(view, sub)
    assert o.basis.startswith("estimated-assumed:")
    assert o.cost == pytest.approx(table_price("gemini-3.1-pro-preview", (2000, 600, 20000, 0), AG))  # orchestrator = Pro
    assert s.basis.startswith("estimated-tier:")
    assert s.cost == pytest.approx(table_price("gemini-3.8-flash", (2000, 600, 20000, 0), AG))  # its stated tier
    assert c["label"] == "estimate (assumed model)" and c["basis"] == "mixed"  # the weakest basis in the total
    assert c["usd"] == pytest.approx(o.cost + s.cost) and c["complete"]
    store.close()


def test_a_total_of_tier_mapped_usage_only_is_labelled_tier_mapped(tmp_path):
    orch, sub = da.run_id(AG, 30), da.run_id(AG, 30, "sub1")
    store = make(tmp_path, [ag_started(orch), ag_started(sub, 50, parent=orch, subagent_type="coder", model_tier="pro"),
                            ag_usage(sub, 1, parent=orch)])
    c = cost(view_for(store.path, tmp_path), AG)
    assert c["basis"].startswith("estimated-tier:") and c["label"] == "estimate (tier-mapped)" and c["note"] is None
    store.close()


def test_a_solo_run_turns_orchestrator_after_a_late_subagent_and_all_its_usage_re_prices(tmp_path):
    solo, late = da.run_id(AG, 40), da.run_id(AG, 40, "late")
    store = make(tmp_path, [ag_started(solo), ag_usage(solo, 1, 40), ag_usage(solo, 2, 35)])
    view = view_for(store.path, tmp_path)
    flash = table_price("gemini-3.8-flash", (2000, 600, 20000, 0), AG)
    pro = table_price("gemini-3.1-pro-preview", (2000, 600, 20000, 0), AG)
    assert cost(view, AG)["usd"] == pytest.approx(2 * flash)
    recomputes = view.context_recomputes
    store.append([ag_started(late, 20, parent=solo, subagent_type="self", model_tier="flash")])
    view.refresh(force=True)
    assert view.context_recomputes == recomputes + 1
    assert [u.cost for u in records(view, solo)] == pytest.approx([pro, pro])  # the earlier usage, re-priced as Pro
    assert cost(view, AG)["usd"] == pytest.approx(2 * pro)
    view.refresh(force=True)  # nothing new: the contexts are not recomputed
    assert view.context_recomputes == recomputes + 1
    store.close()


def ag_images(run, n, minutes=30, *, parent=None, images=1):
    return da.usage(run, at(minutes), f"img{n}", kind=AG, model="imagen-3.0-generate-002", tokens=(0, 0, 0, 0),
                    parent=parent, billing="api", images=images)


def test_an_image_generator_runs_images_are_priced_per_image_and_counted(tmp_path):
    orch, img = da.run_id(AG, 50), da.run_id(AG, 50, "img")
    store = make(tmp_path, [ag_started(orch), ag_started(img, 50, parent=orch, subagent_type="image-generator",
                                                          model_tier="flash"),
                            ag_usage(img, 1, parent=orch), ag_images(img, 1, parent=orch), ag_images(img, 2, parent=orch)])
    view = view_for(store.path, tmp_path)
    text = table_price("gemini-3.8-flash", (2000, 600, 20000, 0), AG)
    c = cost(view, AG)
    assert c["usd"] == pytest.approx(text + 2 * 0.04, abs=1e-9) and c["complete"]
    assert c["note"] == "incl. 2 images"
    assert c["label"] == "estimate (tier-mapped)"  # the weakest basis: the text's tier mapping (the images are list price)
    total = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]
    assert total["images"] == 2 and total["requests"] == 3 and total["total"] == 22600  # images add no tokens
    models = api.usage(view, "off", NOW)["windows"]["today"]["models"][AG]
    assert models["imagen-3.0-generate-002"]["cost"]["usd"] == pytest.approx(0.08)
    assert models["imagen-3.0-generate-002"]["cost"]["label"] == "estimate (API list price)"
    assert models["imagen-3.0-generate-002"]["cost"]["note"] == "incl. 2 images"
    assert set(models) == {"other", "imagen-3.0-generate-002"}  # the text row: the source reported no model
    assert models["other"]["cost"]["note"] is None and models["other"]["images"] == 0
    full = api.usage(view, "full", NOW)["windows"]["today"]["models"][AG]["other"]
    assert full["cost"]["note"] == "incl. 2 images" and full["cost"]["usd"] is None  # a count, never an amount, at full
    assert full["images"] == 2
    store.close()


def test_one_image_is_singular_and_no_images_means_no_note(tmp_path):
    solo, img = da.run_id(AG, 51), da.run_id(AG, 51, "img")
    store = make(tmp_path, [ag_started(solo), ag_usage(solo, 1), ag_images(img, 1, parent=solo)])
    assert cost(view_for(store.path, tmp_path), AG)["note"] == "incl. 1 image"
    store.close()
    other = make(tmp_path, [ag_started(solo), ag_usage(solo, 1)], name="b.sqlite3")
    assert cost(view_for(other.path, tmp_path), AG)["note"] is None
    other.close()
    assert api.image_note(0) is None and api.image_note(-1) is None and api.image_note(44) == "incl. 44 images"


def test_an_image_that_cannot_be_priced_is_not_in_the_note(tmp_path):
    """(review) the note says the cost includes the images: an image the table cannot price (here: on a model priced per
    token only) is not in that cost, so it is not counted in the note either."""
    run = da.run_id(AG, 53)
    priced = ag_images(run, 1)
    unpriced = da.usage(run, at(29), "img2", kind=AG, model="gemini-3.8-flash", tokens=(0, 0, 0, 0), billing="api",
                        images=1)
    store = make(tmp_path, [ag_started(run), priced, unpriced])
    total = api.usage(view_for(store.path, tmp_path), "off", NOW)["windows"]["today"]["kinds"][AG]
    assert total["images"] == 1 and total["cost"]["note"] == "incl. 1 image"
    assert total["cost"]["complete"] is False  # one of the two requests is unpriced: shown as "at least"
    store.close()


@pytest.mark.parametrize("images", [True, "2", 2.0, -1, 10 ** 7])
def test_a_planted_image_count_is_not_counted(tmp_path, images):
    """A row that bypassed the schema (planted in the store file) never moves the count; the pricer refuses it too (review:
    10**7 planted images used to be priced at $400,000)."""
    run = da.run_id(AG, 52)
    store = make(tmp_path, [ag_started(run), ag_images(run, 1, images=1)])
    with store._conn:  # plant a bad count straight into the stored row's data
        row = store._conn.execute("SELECT seq, body FROM events WHERE type = 'usage'").fetchone()
        body = json.loads(row[1])
        body["data"]["images"] = images
        store._conn.execute("UPDATE events SET body = ? WHERE seq = ?", (json.dumps(body), row[0]))
    total = api.usage(view_for(store.path, tmp_path), "off", NOW)["windows"]["today"]["kinds"][AG]
    assert total["images"] == 0 and total["cost"]["note"] is None
    assert total["cost"]["usd"] is None and total["cost"]["basis"] == "unknown"  # the only event: unpriced, not $0.04 x n
    store.close()


def test_a_changed_assumed_model_setting_re_prices_at_the_next_refresh(tmp_path):
    solo = da.run_id(AG, 60)
    store = make(tmp_path, [ag_started(solo), ag_usage(solo, 1)])
    view = view_for(store.path, tmp_path)
    assert cost(view, AG)["usd"] == pytest.approx(table_price("gemini-3.8-flash", (2000, 600, 20000, 0), AG))
    (tmp_path / "billing.json").write_text(json.dumps(
        {"version": 1, "billing": {}, "assumed_models": {"antigravity": {"solo": "gemini-3.1-pro-preview"}}}),
        encoding="utf-8")
    view.refresh(force=True)
    assert cost(view, AG)["usd"] == pytest.approx(table_price("gemini-3.1-pro-preview", (2000, 600, 20000, 0), AG))
    store.close()


def test_the_billing_setting_labels_estimated_costs_from_the_same_settings(tmp_path):
    run = da.run_id("claude-code", 3)
    store = make(tmp_path, [da.started(run, at(60), model="claude-opus-5-5"),
                            da.usage(run, at(30), 1, model="claude-opus-5-5")])
    (tmp_path / "billing.json").write_text(json.dumps({"version": 1, "billing": {"claude-code": "api"}}),
                                           encoding="utf-8")
    assert cost(view_for(store.path, tmp_path), "claude-code")["label"] == "estimate (API list price)"
    store.close()


def test_the_s1_contract_holds_for_the_context_pricer_too(tmp_path):
    """Duck-typed and validated; a wrong call shape (a TypeError) is counted, never a crash or a silent zero."""
    solo = da.run_id(AG, 70)
    store = make(tmp_path, [ag_started(solo), ag_usage(solo, 1)])
    wrong = api.AgentsView(store.path, clock=lambda: NOW, local_tz=timezone.utc, contexts=prices.antigravity_contexts,
                           context_pricer=lambda data, ts, *, kind: prices.Price(1.0, "estimated:x"))
    c = cost(wrong, AG)
    assert c["usd"] is None and wrong.pricer_errors > 0
    assert api.health(wrong, None, NOW)["pricer_errors"] == wrong.pricer_errors
    broken = api.AgentsView(store.path, clock=lambda: NOW, local_tz=timezone.utc, contexts=lambda events: 1 / 0,
                            context_pricer=prices.price_usage_in_context)
    assert cost(broken, AG)["usd"] is None and broken.pricer_errors > 0  # no context: unknown, counted
    store.close()


@pytest.mark.parametrize("bases, weakest", [
    (set(), None),
    ({"unknown"}, None),
    ({"reported"}, "reported"),
    ({"reported", "estimated:2026-11-17.1"}, "estimated"),
    ({"estimated:2026-11-17.1", "estimated-tier:2026-11-17.1"}, "estimated-tier"),
    ({"estimated-tier:v", "estimated-assumed:v", "estimated:v"}, "estimated-assumed"),
    ({"estimated-assumed:v", "unknown"}, "estimated-assumed"),
    ({"bogus:v"}, None),
])
def test_the_weakest_basis(bases, weakest):
    assert api.weakest_basis(bases) == weakest


def test_the_production_config_wires_a6(tmp_path):
    env = {"LOCALAPPDATA": str(tmp_path)}
    (tmp_path / "MissionControl").mkdir()
    (tmp_path / "MissionControl" / "app-secret").write_text("cd" * 32, encoding="ascii")
    config = api.config_from_environment(env, check=lambda p: None)
    assert config.pricer is prices.price_usage and config.context_pricer is prices.price_usage_in_context
    assert config.contexts is prices.antigravity_contexts and config.billing_for is prices.billing_for
    assert config.load_settings().status == "defaults"  # %LOCALAPPDATA% under the given env: none there
    billing = tmp_path / "MissionControl" / "agents" / "billing.json"
    billing.parent.mkdir(parents=True)
    billing.write_text(json.dumps({"version": 1, "billing": {"claude-code": "credits"}}), encoding="utf-8")
    assert config.load_settings().by_kind["claude-code"] == "credits"


# --- a large store with Antigravity links (the numbers go in the report) ------------------------------------------------------
@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
@pytest.mark.timeout(180)
@pytest.mark.machine_dependent("a speed or load bound set for this PC; the spare PC is slower or busier")
def test_a_100k_store_with_antigravity_contexts_stays_within_the_bounds(tmp_path, capsys):
    rng = random.Random(7)
    claude = [da.run_id("claude-code", n) for n in range(200)]
    tops = [da.run_id(AG, n) for n in range(150)]
    subs = [(da.run_id(AG, n, f"s{n}"), tops[n % 75]) for n in range(150)]  # 75 orchestrators, 75 solo runs
    store = Store(tmp_path / "big.sqlite3", Salt.fixed(), checkpoint_every=0)
    first = [ag_started(t, 3000) for t in tops]
    store.append(first)
    total, n = len(first), 0
    pending_subs = list(subs)
    while total < 100_000:
        batch = []
        for _ in range(5000):
            n += 1
            ts_min = rng.randint(1, 2 * 24 * 60)
            pick = rng.random()
            if pick < 0.3:
                run = rng.choice(claude)
                batch.append(da.usage(run, at(ts_min), n, model=rng.choice(["claude-sonnet-5-5", "claude-opus-5-5"]),
                                      tokens=tuple(rng.randint(0, 500) for _ in range(4))))
            elif pick < 0.6:
                run = rng.choice(tops)
                batch.append(ag_usage(run, n, ts_min, tokens=tuple(rng.randint(0, 500) for _ in range(3)) + (0,)))
            elif pick < 0.62 and pending_subs:  # subagents arrive over time: their parents turn orchestrator late
                sub, parent = pending_subs.pop()
                batch.append(ag_started(sub, ts_min, parent=parent, subagent_type="research", model_tier="flash"))
            elif pick < 0.8:
                sub, parent = rng.choice(subs)
                batch.append(ag_usage(sub, n, ts_min, parent=parent, tokens=(100, 50, 400, 0)))
            else:
                run = rng.choice(claude)
                batch.append(da.status(run, at(ts_min), rng.choice(["working", "idle"])))
        store.append(batch)
        total += len(batch)
    view = view_for(store.path, tmp_path)
    refreshes, start, longest = 0, time.perf_counter(), 0.0
    while True:
        t0 = time.perf_counter()
        status = view.refresh(force=True)
        longest = max(longest, time.perf_counter() - t0)
        refreshes += 1
        if not status["partial"]:
            break
    catch_up = time.perf_counter() - start
    t0 = time.perf_counter()
    result = api.usage(view, "off", NOW)
    usage_ms = (time.perf_counter() - t0) * 1000
    # a late link on a solo run with plenty of usage: one recomputation, that run's usage re-priced
    solo = tops[-1]
    store.append([ag_started(da.run_id(AG, 999, "late"), 1, parent=solo, subagent_type="self", model_tier="pro")])
    t0 = time.perf_counter()
    view.refresh(force=True)
    late_ms = (time.perf_counter() - t0) * 1000
    with capsys.disabled():
        print(f"\n[a3 pricing 100k] events={total} refreshes={refreshes} catch_up={catch_up:.2f}s "
              f"longest_refresh={longest:.2f}s context_recomputes={view.context_recomputes} "
              f"ag_runs={view.state().context_runs} usage_route={usage_ms:.0f}ms late_link_refresh={late_ms:.0f}ms "
              f"pricer_errors={view.pricer_errors}")
    week = result["windows"]["week"]["kinds"]
    assert week[AG]["cost"]["complete"] and week[AG]["cost"]["label"] == "estimate (assumed model)"
    assert view.pricer_errors == 0
    assert view.context_recomputes <= refreshes + 1  # at most once per refresh, never per event
    assert longest < api.MAX_SECONDS_PER_REFRESH + 1.5 and usage_ms < 2000 and late_ms < 2000
    store.close()


def test_hc_app_a_rebuild_is_swapped_in_only_once_its_antigravity_usage_is_priced(tmp_path):
    """HC-app (second review): a rewrite's shadow rebuild must not be swapped in with Antigravity usage still unpriced,
    or the first answer after it shows those costs as unknown (and partial). A clock that moves on every read makes
    each refresh price only a few runs, as a busy machine would."""
    runs = [da.run_id(AG, 300 + n) for n in range(30)]
    store = make(tmp_path, [e for run in runs for e in (ag_started(run), ag_usage(run, 1))])
    tick = [1000.0]

    def mono():
        tick[0] += 0.05
        return tick[0]

    view = view_for(store.path, tmp_path, mono=mono, rebuild_every_s=1e9)
    while view.refresh(force=True)["partial"]:
        pass
    before = {(u.run_id, u.cost, u.basis) for u in view.state().usage}
    assert before and all(cost is not None for _, cost, _ in before)
    late = da.run_id(AG, 400)
    store.append([da.started(late, at(50), kind=AG, model=None)])
    view.refresh(force=True)
    store.append([da.started(late, at(50), kind=AG, model=None, project="Late")])  # filled in place: a shadow rebuild
    status = None
    for _ in range(200):
        status = view.refresh(force=True)
        if view.swaps:
            break
    assert view.swaps == 1 and view.rebuilds == {"rewritten": 1}
    # the first answer after the swap: every request priced, as before, and not partial
    assert not view.state().ag_pending and status is not None and not status["partial"]
    assert {(u.run_id, u.cost, u.basis) for u in view.state().usage} == before
    store.close()
