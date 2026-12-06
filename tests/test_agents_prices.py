"""Stage 3 A6: the price table and the pricer (price_usage), per-source billing, and the Claude 1-hour cache-write split.

EXPECTED below is a TEST-LOCAL copy of docs/v3-prices-input.md, typed from that file (USD per 1M tokens), never read from
core/agents/prices.json: a typo in either one fails the table-driven test."""

import copy
import json
import math
import random

import agents_fixtures as fx
import pytest

from core.agents import prices, schema
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.prices import Price, price_usage
from core.agents.salt import Salt
from core.agents.store import Store

M = 1_000_000
TS = "2026-11-16T12:00:00.000Z"
# (model, a day inside the row, tier: "low"/"high"/None, {price key: USD per 1M})  -- from docs/v3-prices-input.md
EXPECTED = [
    ("claude-opus-5-5", "2026-11-16", None, {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write_5m": 5.00,
                                            "cache_write_1h": 8.00}),
    ("claude-sonnet-5-5", "2026-11-16", None, {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_write_5m": 2.50,
                                              "cache_write_1h": 4.00}),
    ("claude-haiku-5-5", "2026-11-16", "low", {"input": 0.10, "output": 0.50}),
    ("claude-haiku-5-5", "2026-11-16", "high", {"input": 0.50, "output": 2.50}),
    ("gemini-3.1-pro-preview", "2026-11-16", "low", {"input": 2.00, "cache_read": 0.20, "output": 12.00}),
    ("gemini-3.1-pro-preview", "2026-11-16", "high", {"input": 4.00, "cache_read": 0.40, "output": 18.00}),
    ("gemini-3.8-flash", "2026-12-31", None, {"input": 0.75, "cache_read": 0.075, "output": 3.75}),
    ("gemini-3.8-flash", "2027-01-01", None, {"input": 1.50, "cache_read": 0.15, "output": 7.50}),
    ("gemini-3.7-flash", "2026-12-31", None, {"input": 0.75, "cache_read": 0.075, "output": 3.75}),
    ("gemini-3.7-flash", "2027-01-01", None, {"input": 1.50, "cache_read": 0.15, "output": 7.50}),
    ("gemini-3.6-flash", "2026-12-31", None, {"input": 0.75, "cache_read": 0.075, "output": 3.75}),
    ("gemini-3.6-flash", "2027-01-01", None, {"input": 1.50, "cache_read": 0.15, "output": 7.50}),
    ("gemini-3.5-flash-lite", "2026-11-16", None, {"input": 0.30, "cache_read": 0.03, "output": 2.50}),
    ("gemini-3.5-flash", "2026-11-16", None, {"input": 1.50, "cache_read": 0.15, "output": 9.00}),
    ("gemini-3.1-flash-lite", "2026-11-16", None, {"input": 0.25, "cache_read": 0.025, "output": 1.50}),
    ("gemini-4-hydrogen", "2026-11-16", None, {"input": 1.50, "cache_read": 0.075, "cache_write": 1.875, "output": 7.50}),
    ("gemini-4-carbon", "2026-11-30", None, {"input": 2.00, "cache_read": 0.10, "output": 10.00}),
    ("gemini-4-carbon", "2026-12-01", None, {"input": 4.00, "cache_read": 0.20, "output": 20.00}),
    ("gemini-4-argon", "2026-11-30", None, {"input": 2.00, "cache_read": 0.10, "output": 10.00}),
    ("gemini-4-argon", "2026-12-01", None, {"input": 4.00, "cache_read": 0.20, "output": 20.00}),
]
KIND = {"claude": "claude-code", "gemini": "antigravity"}
TIER_PROMPT = {"claude-haiku-5-5": {"low": 1_000, "high": 100_001}, "gemini-3.1-pro-preview": {"low": 1_000, "high": 200_001}}


def usage(model, input=0, output=0, cache_read=0, cache_write=0, **extra):
    return {"model": model, "input": input, "output": output, "cache_read": cache_read, "cache_write": cache_write,
            "cost_basis": "unknown", "billing": "api", **extra}


def kind_of(model):
    return KIND[model.split("-")[0]]


@pytest.fixture(scope="module")
def table():
    return prices.load_table()


# A8: per-image prices (USD per image), from docs/v3-prices-input.md "Imagen", confirmed by the user on 2026-11-17
EXPECTED_IMAGES = {"imagen-3.0-generate-002": 0.04}


def test_every_model_in_the_input_is_in_the_table_and_nothing_else(table):
    assert set(table.models) == {row[0] for row in EXPECTED} | set(EXPECTED_IMAGES)
    assert table.table_version == "2026-11-17.1" and table.cost_basis == "estimated:2026-11-17.1"


def image_usage(images, model="imagen-3.0-generate-002", **tokens):
    return usage(model, images=images, **tokens)


@pytest.mark.parametrize("ts", ["2026-11-16T12:00:00.000Z", "2026-12-01T08:00:00.000Z", "2027-07-01T00:00:00.000Z"])
def test_images_are_priced_per_image_at_any_date(table, ts):
    for n in (1, 2, 44):
        price = price_usage(image_usage(n), ts, kind="antigravity", table=table)
        assert price.cost_usd == pytest.approx(n * EXPECTED_IMAGES["imagen-3.0-generate-002"], rel=1e-12)
        assert price.cost_basis == table.cost_basis  # labelled like every other list-price estimate


def test_the_image_price_is_per_image_not_per_million(table):
    period = table.models["imagen-3.0-generate-002"][0]
    assert (period.valid_from, period.valid_to) == (None, None)
    assert dict(period.tiers[0].prices) == {"image": prices.Decimal("0.04")}


@pytest.mark.parametrize("data", [
    image_usage(1, input=10),  # tokens on the image model: it has no token price, so never partly priced
    image_usage(1, model="gemini-3.8-flash"),  # images on a model without an image price
    image_usage(-1), image_usage(True), image_usage("1"), image_usage(1.0), image_usage(10 ** 16),
    image_usage(10 ** 6 + 1),  # (review) past the schema's bound: unknown, never 40,000 dollars
])
def test_images_that_cannot_be_priced_are_unknown(table, data):
    assert price_usage(data, TS, kind="antigravity", table=table) == Price(None, "unknown")


def test_zero_or_absent_images_leave_token_pricing_unchanged(table):
    plain = price_usage(usage("gemini-3.8-flash", input=M), TS, kind="antigravity", table=table)
    assert plain.cost_usd == pytest.approx(0.75)
    assert price_usage(image_usage(0, model="gemini-3.8-flash", input=M), TS, kind="antigravity", table=table) == plain
    assert price_usage(image_usage(None, model="gemini-3.8-flash", input=M), TS, kind="antigravity",
                       table=table) == plain
    nothing = price_usage(image_usage(0), TS, kind="antigravity", table=table)
    assert nothing.cost_usd == 0.0  # an image event with no images costs nothing (never seen: the adapter writes 1)


def test_an_image_usage_event_in_context_keeps_its_real_model(table):
    price = prices.price_usage_in_context(image_usage(2), TS, kind="antigravity", run_class="subagent",
                                          chain=({"subagent_type": "image-generator", "model_tier": "flash"},), table=table)
    assert price == Price(pytest.approx(0.08), table.cost_basis)  # never "assumed": the model is stated


def _image_table(tier):
    return {"schema": 1, "table_version": "2026-11-17.1", "currency": "USD", "per_tokens": 1_000_000, "region": "global",
            "models": {"imagen-3.0-generate-002": [{"valid_from": None, "valid_to": None, "tiers": [tier]}]}}


@pytest.mark.parametrize("tier,ok", [
    ({"prompt_up_to": None, "image": 0.04}, True),
    ({"prompt_up_to": None, "input": 1, "output": 2, "image": 0.04}, True),
    ({"prompt_up_to": None, "input": 1, "image": 0.04}, False),  # a token price needs both input and output
    ({"prompt_up_to": None}, False),
    ({"prompt_up_to": None, "image": -0.04}, False),
    ({"prompt_up_to": None, "image": "0.04"}, False),
    ({"prompt_up_to": None, "image": True}, False),
    ({"prompt_up_to": None, "images": 0.04}, False),  # an unknown key
])
def test_an_image_tier_is_validated(tier, ok):
    if ok:
        assert prices.validate_table(_image_table(tier)).models["imagen-3.0-generate-002"]
    else:
        with pytest.raises(prices.PriceTableError):
            prices.validate_table(_image_table(tier))


@pytest.mark.parametrize("model,day,tier,expected", EXPECTED, ids=[f"{r[0]}@{r[1]}:{r[2]}" for r in EXPECTED])
def test_every_row_of_the_input_is_priced_exactly(table, model, day, tier, expected):
    ts = f"{day}T12:00:00.000Z"
    prompt = TIER_PROMPT.get(model, {}).get(tier, 1_000) if tier else 1_000
    for key, per_m in expected.items():
        # one request whose prompt sits in the tier, priced for one token kind at a time (plus the input that sets the tier)
        counts = {"input": prompt}
        if key == "input":
            want = prompt * per_m / M
        elif key in ("cache_read", "cache_write"):
            counts = {"input": 1, key: prompt - 1}
            want = (1 * expected["input"] + (prompt - 1) * per_m) / M
        elif key in ("cache_write_5m", "cache_write_1h"):
            extra = {"cache_write_1h": prompt - 1} if key == "cache_write_1h" else {}
            got = price_usage(usage(model, input=1, cache_write=prompt - 1, **extra), ts, kind=kind_of(model), table=table)
            assert got.cost_usd == pytest.approx((expected["input"] + (prompt - 1) * per_m) / M, rel=1e-12), key
            assert got.cost_basis == "estimated:2026-11-17.1"
            continue
        else:  # output
            counts = {"input": prompt, "output": 12_345}
            want = (prompt * expected["input"] + 12_345 * per_m) / M
        got = price_usage(usage(model, **counts), ts, kind=kind_of(model), table=table)
        assert got.cost_usd == pytest.approx(want, rel=1e-12), key
        assert got.cost_basis == "estimated:2026-11-17.1" and schema.COST_BASIS_RX.fullmatch(got.cost_basis)


def test_a_known_total_to_the_cent(table):
    got = price_usage(usage("gemini-3.1-pro-preview", input=200_000, output=1_000_000), TS, kind="antigravity", table=table)
    assert got == Price(12.4, "estimated:2026-11-17.1")
    got = price_usage(usage("claude-opus-5-5", input=1_000_000, output=1_000_000, cache_read=1_000_000,
                            cache_write=2_000_000, cache_write_1h=1_000_000), TS, kind="claude-code", table=table)
    assert got.cost_usd == pytest.approx(4 + 20 + 0.2 + 5 + 8, rel=1e-12)


@pytest.mark.parametrize("model,limit,low,high", [("gemini-3.1-pro-preview", 200_000, (2.00, 12.00), (4.00, 18.00)),
                                                  ("claude-haiku-5-5", 100_000, (0.10, 0.50), (0.50, 2.50))])
def test_tier_boundaries_exactly_at_and_one_over(table, model, limit, low, high):
    kind = kind_of(model)
    at = price_usage(usage(model, input=limit, output=1000), TS, kind=kind, table=table)
    over = price_usage(usage(model, input=limit + 1, output=1000), TS, kind=kind, table=table)
    assert at.cost_usd == pytest.approx((limit * low[0] + 1000 * low[1]) / M, rel=1e-12)
    assert over.cost_usd == pytest.approx(((limit + 1) * high[0] + 1000 * high[1]) / M, rel=1e-12)


def test_the_tier_counts_cache_tokens_in_the_prompt(table):
    # 150K input + 50K cache read = exactly 200K: the low tier; one more cache-read token: the high tier for every part
    at = price_usage(usage("gemini-3.1-pro-preview", input=150_000, cache_read=50_000), TS, kind="antigravity", table=table)
    over = price_usage(usage("gemini-3.1-pro-preview", input=150_000, cache_read=50_001), TS, kind="antigravity", table=table)
    assert at.cost_usd == pytest.approx((150_000 * 2.00 + 50_000 * 0.20) / M, rel=1e-12)
    assert over.cost_usd == pytest.approx((150_000 * 4.00 + 50_001 * 0.40) / M, rel=1e-12)
    # output never moves the tier
    big_out = price_usage(usage("gemini-3.1-pro-preview", input=10, output=900_000), TS, kind="antigravity", table=table)
    assert big_out.cost_usd == pytest.approx((10 * 2.00 + 900_000 * 12.00) / M, rel=1e-12)


# A8 (the user, 2026-11-17): a valid_to day ends at midnight PACIFIC time. Both changeovers fall in standard time (PST,
# UTC-8), so the new price starts at 08:00 UTC on the first new day.
@pytest.mark.parametrize("model,last_old,first_new,old,new", [
    ("gemini-3.8-flash", "2026-12-31", "2027-01-01", 0.75, 1.50),
    ("gemini-3.7-flash", "2026-12-31", "2027-01-01", 0.75, 1.50),
    ("gemini-4-carbon", "2026-11-30", "2026-12-01", 2.00, 4.00),
    ("gemini-4-argon", "2026-11-30", "2026-12-01", 2.00, 4.00),
])
def test_validity_date_boundaries_are_pacific_midnight(table, model, last_old, first_new, old, new):
    def cost(ts):
        return price_usage(usage(model, input=M), ts, kind="antigravity", table=table).cost_usd
    assert cost(f"{last_old}T08:00:00.000Z") == pytest.approx(old)  # 00:00 PST on the last old day
    assert cost(f"{first_new}T00:00:00.000Z") == pytest.approx(old)  # UTC midnight: still 16:00 PST the day before
    assert cost(f"{first_new}T07:59:59.999Z") == pytest.approx(old)  # 23:59:59.999 PST
    assert cost(f"{first_new}T08:00:00.000Z") == pytest.approx(new)  # 00:00 PST on the first new day
    assert cost("2030-06-01T00:00:00.000Z") == pytest.approx(new)
    # an offset time is placed on its Pacific day, whatever its own zone
    assert cost(f"{first_new}T08:30:00+01:00") == pytest.approx(old)  # 07:30Z, 23:30 PST
    assert cost(f"{first_new}T00:00:00-08:00") == pytest.approx(new)
    assert cost(f"{last_old}T23:59:59.999-08:00") == pytest.approx(old)


@pytest.mark.parametrize("ts,day", [
    ("2026-12-01T07:59:59.999Z", "2026-11-30"), ("2026-12-01T08:00:00.000Z", "2026-12-01"),  # PST, the Dec changeover
    ("2027-01-01T07:59:59.999Z", "2026-12-31"), ("2027-01-01T08:00:00.000Z", "2027-01-01"),  # PST, the Jan changeover
    ("2027-07-15T06:59:59.999Z", "2027-07-14"), ("2027-07-15T07:00:00.000Z", "2027-07-15"),  # summer: PDT, UTC-7
    ("2027-03-14T09:59:59.000Z", "2027-03-14"), ("2027-03-14T10:00:00.000Z", "2027-03-14"),  # into PDT (2nd Sun of Mar)
    ("2027-03-15T06:59:59.000Z", "2027-03-14"), ("2027-03-15T07:00:00.000Z", "2027-03-15"),  # first PDT midnight
    ("2027-11-07T07:59:59.000Z", "2027-11-07"), ("2027-11-07T08:00:00.000Z", "2027-11-07"),  # back to PST (1st Sun Nov)
    ("2027-11-08T07:59:59.000Z", "2027-11-07"), ("2027-11-08T08:00:00.000Z", "2027-11-08"),  # first PST midnight
    ("2026-11-01T06:59:59.000Z", "2026-10-31"), ("2026-11-02T07:59:59.000Z", "2026-11-01"),
])
@pytest.mark.parametrize("database", [True, False], ids=["zoneinfo", "fixed-rule"])
def test_pacific_day_with_and_without_the_tz_database(monkeypatch, ts, day, database):
    if not database:
        monkeypatch.setattr(prices, "_ZONE", [None])  # what a Python without tzdata gets
    else:
        assert prices._zone() is not None, "tzdata is expected in the venv (pulled in by pandas)"
    assert prices._price_day(ts) == day


def test_the_fixed_rule_matches_the_tz_database_every_hour_for_three_years():
    from datetime import datetime, timedelta, timezone
    zone = prices._zone()
    assert zone is not None
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for _ in range(3 * 366 * 24):
        assert prices.us_pacific_offset(moment) == moment.astimezone(zone).utcoffset(), moment
        moment += timedelta(hours=1)


def test_a_zone_lookup_failure_falls_back_to_the_rule(monkeypatch):
    import zoneinfo
    def broken(_name):
        raise zoneinfo.ZoneInfoNotFoundError("no tzdata")
    monkeypatch.setattr(prices, "_ZONE", [])
    monkeypatch.setattr(zoneinfo, "ZoneInfo", broken)
    assert prices._zone() is None
    assert prices._price_day("2026-12-01T07:59:59.999Z") == "2026-11-30"


def test_history_is_priced_at_its_own_time(table):
    a = price_usage(usage("gemini-3.8-flash", input=M), "2026-12-15T00:00:00.000Z", kind="antigravity", table=table)
    b = price_usage(usage("gemini-3.8-flash", input=M), "2027-02-15T00:00:00.000Z", kind="antigravity", table=table)
    assert (a.cost_usd, b.cost_usd) == (pytest.approx(0.75), pytest.approx(1.50))


@pytest.mark.parametrize("data", [
    usage("gemini-9-ultra", input=10), usage("other", input=10), usage("claude-opus-5-5[1m]", input=10),
    usage("claude-opus-5-5-20261101", input=10), usage("Claude-Opus-5-5", input=10), usage(None, input=10),
    {"input": 10, "output": 1, "cache_read": 0, "cache_write": 0},
])
def test_an_unknown_model_is_unknown(table, data):
    assert price_usage(data, TS, kind="claude-code", table=table) == Price(None, "unknown")


def test_haiku_with_cache_tokens_is_unknown_not_partly_priced(table):
    assert price_usage(usage("claude-haiku-5-5", input=10, cache_read=1), TS, kind="claude-code", table=table).cost_usd is None
    assert price_usage(usage("claude-haiku-5-5", input=10, cache_write=1), TS, kind="claude-code", table=table).cost_usd is None
    assert price_usage(usage("claude-haiku-5-5", input=10), TS, kind="claude-code", table=table).cost_usd == pytest.approx(1e-6)


def test_a_gemini_cache_write_without_a_price_is_unknown(table):
    assert price_usage(usage("gemini-3.8-flash", input=10, cache_write=5), TS, kind="antigravity", table=table).cost_usd is None
    hydrogen = price_usage(usage("gemini-4-hydrogen", cache_write=M, cache_write_1h=M // 2), TS, kind="antigravity", table=table)
    assert hydrogen.cost_usd == pytest.approx(1.875)  # one cache-write price for both durations


def test_thinking_is_priced_as_output(table):
    base = price_usage(usage("gemini-3.5-flash", input=1000, output=1000), TS, kind="antigravity", table=table).cost_usd
    more = price_usage(usage("gemini-3.5-flash", input=1000, output=1000, thinking=2000), TS, kind="antigravity",
                       table=table).cost_usd
    assert more - base == pytest.approx(2000 * 9.00 / M, rel=1e-9)


def test_claude_cache_writes_split_into_5_minute_and_1_hour(table):
    five = price_usage(usage("claude-sonnet-5-5", cache_write=M), TS, kind="claude-code", table=table).cost_usd
    mixed = price_usage(usage("claude-sonnet-5-5", cache_write=M, cache_write_1h=M // 4), TS, kind="claude-code", table=table)
    assert five == pytest.approx(2.50) and mixed.cost_usd == pytest.approx(0.75 * 2.50 + 0.25 * 4.00)
    too_many = usage("claude-sonnet-5-5", cache_write=10, cache_write_1h=11)
    assert price_usage(too_many, TS, kind="claude-code", table=table).cost_usd is None


@pytest.mark.parametrize("bad", [
    {"input": -1}, {"output": 1.5}, {"cache_read": True}, {"cache_write": "3"}, {"thinking": -2}, {"input": None},
    {"output": float("nan")}, {"cache_write_1h": 10 ** 16}, {"input": 10 ** 16},
])
def test_odd_counts_are_unknown(table, bad):
    data = {**usage("claude-opus-5-5", input=1, output=1), **bad}
    assert price_usage(data, TS, kind="claude-code", table=table) == Price(None, "unknown")
    # the count check itself says unknown; the never-raise wrapper is only a safety net, not the rule
    assert prices._price_usage(data, TS, "claude-code", table) == Price(None, "unknown")


@pytest.mark.parametrize("ts", ["", "yesterday", "2026-11-16", "2026-11-16T10:00:00", None, 5, "2026-02-30T00:00:00.000Z",
                                "x" * 100])
def test_an_odd_time_is_unknown(table, ts):
    assert price_usage(usage("claude-opus-5-5", input=1), ts, kind="claude-code", table=table).cost_usd is None


@pytest.mark.parametrize("kind", ["other", "", None, "cursor", 3])
def test_an_unknown_kind_is_unknown(table, kind):
    assert price_usage(usage("claude-opus-5-5", input=1), TS, kind=kind, table=table).cost_usd is None


def test_prices_belong_to_the_model_whoever_ran_it(table):
    a = price_usage(usage("claude-opus-5-5", input=M), TS, kind="claude-code", table=table)
    b = price_usage(usage("claude-opus-5-5", input=M), TS, kind="dashboard-sdk", table=table)
    assert a == b == Price(4.0, "estimated:2026-11-17.1")


def test_the_pricer_never_raises_on_random_input(table):
    rng = random.Random(6)
    values = [None, -1, 0, 1, 2 ** 70, 1.5, float("inf"), "1", True, [], {}, "claude-opus-5-5", "gemini-3.8-flash", "other"]
    for _ in range(3000):
        data = {k: rng.choice(values) for k in rng.sample(["model", "input", "output", "cache_read", "cache_write",
                                                           "cache_write_1h", "thinking", "x"], rng.randint(0, 8))}
        got = price_usage(rng.choice([data, None, [], "x", 3]), rng.choice([TS, None, "bad", 1]),
                          kind=rng.choice(["claude-code", "antigravity", None, "other"]), table=table)
        assert isinstance(got, Price)
        assert got.cost_usd is None or (math.isfinite(got.cost_usd) and got.cost_usd >= 0)
        assert schema.COST_BASIS_RX.fullmatch(got.cost_basis)
        assert (got.cost_usd is None) == (got.cost_basis == "unknown")


def test_the_default_table_is_the_shipped_one_and_loads_once(monkeypatch):
    monkeypatch.setattr(prices, "_DEFAULT", [])
    calls = []
    real = prices.load_table
    monkeypatch.setattr(prices, "load_table", lambda path=None: calls.append(path) or real(path))
    assert price_usage(usage("claude-opus-5-5", input=M), TS, kind="claude-code") == Price(4.0, "estimated:2026-11-17.1")
    price_usage(usage("claude-opus-5-5", input=M), TS, kind="claude-code")
    assert calls == [None]


def test_a_broken_shipped_table_fails_closed_to_unknown(monkeypatch, tmp_path):
    bad = tmp_path / "prices.json"
    bad.write_text("{", encoding="utf-8")
    monkeypatch.setattr(prices, "DEFAULT_TABLE", bad)
    monkeypatch.setattr(prices, "_DEFAULT", [])
    assert price_usage(usage("claude-opus-5-5", input=M), TS, kind="claude-code") == Price(None, "unknown")


# --- the table file: validated, fails closed ---------------------------------------------------------------------------------
def shipped() -> dict:
    return json.loads(prices.DEFAULT_TABLE.read_text(encoding="utf-8"))


def mutate(doc: dict, how: str) -> dict:
    doc = copy.deepcopy(doc)
    flash = doc["models"]["gemini-3.8-flash"]
    pro = doc["models"]["gemini-3.1-pro-preview"][0]["tiers"]
    if how == "negative":
        pro[0]["input"] = -1
    elif how == "nan_string":
        pro[0]["input"] = "2.00"
    elif how == "bool":
        pro[0]["output"] = True
    elif how == "overlap":
        flash[1]["valid_from"] = "2026-12-31"
    elif how == "open_overlap":
        flash[0]["valid_to"] = None
    elif how == "bad_date":
        flash[0]["valid_to"] = "2026-02-30"
    elif how == "reversed":
        flash[1]["valid_to"] = "2026-01-01"
    elif how == "tier_order":
        pro[0]["prompt_up_to"], pro[1]["prompt_up_to"] = None, 200_000
    elif how == "tier_not_ascending":
        pro.insert(1, {"prompt_up_to": 100_000, "input": 1, "output": 1})
    elif how == "no_output":
        del pro[0]["output"]
    elif how == "unknown_key":
        pro[0]["cache_storage"] = 1.0
    elif how == "unknown_top":
        doc["discount"] = 0.5
    elif how == "version":
        doc["table_version"] = "latest"
    elif how == "region":
        doc["region"] = "us-central1"
    elif how == "model_name":
        doc["models"]["C:\\models\\x"] = doc["models"].pop("gemini-3.5-flash")
    elif how == "other_model":
        doc["models"]["other"] = doc["models"].pop("gemini-3.5-flash")
    elif how == "both_cache_writes":
        doc["models"]["gemini-4-hydrogen"][0]["tiers"][0]["cache_write_5m"] = 1.0
    elif how == "empty":
        doc["models"] = {}
    elif how == "schema":
        doc["schema"] = 2
    elif how == "huge_price":
        pro[0]["input"] = 1e9
    return doc


@pytest.mark.parametrize("how", ["negative", "nan_string", "bool", "overlap", "open_overlap", "bad_date", "reversed",
                                 "tier_order", "tier_not_ascending", "no_output", "unknown_key", "unknown_top", "version",
                                 "region", "model_name", "other_model", "both_cache_writes", "empty", "schema",
                                 "huge_price"])
def test_a_malformed_table_fails_closed(tmp_path, how):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(mutate(shipped(), how)), encoding="utf-8")
    with pytest.raises(prices.PriceTableError) as caught:
        prices.load_table(path)
    assert "2.00" not in str(caught.value) and "us-central1" not in str(caught.value)  # never echoes a value


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"schema": 1, "x": NaN}', b"\xff\xfe", b" " * (300 * 1024)])
def test_an_unreadable_table_fails_closed(tmp_path, raw):
    path = tmp_path / "prices.json"
    path.write_bytes(raw)
    with pytest.raises(prices.PriceTableError):
        prices.load_table(path)
    with pytest.raises(prices.PriceTableError):
        prices.load_table(tmp_path / "missing.json")


def test_the_shipped_table_is_valid_and_its_unverified_prices_are_marked():
    doc = shipped()
    prices.validate_table(doc)
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        period = doc["models"][model][0]
        assert period["verified"] is False and set(period["unverified"]) == {"cache_write_5m", "cache_write_1h"}
    assert "cache_read" not in json.dumps(doc["models"]["claude-haiku-5-5"])  # Haiku cache prices were not given
    for model in ("gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon"):
        assert all(p["id_verified"] is False for p in doc["models"][model])
    assert doc["source"].startswith("docs/v3-prices-input.md") and doc["region"] == "global"


# --- billing ------------------------------------------------------------------------------------------------------------
def test_billing_defaults_follow_the_input():
    assert prices.billing_for("claude-code") == "subscription" and prices.billing_for("antigravity") == "api"
    assert prices.billing_for("codex") is None and prices.billing_for("nope") is None and prices.billing_for(None) is None


def test_a_missing_billing_file_gives_the_defaults(tmp_path):
    before = prices.BILLING_STATS["defaults"]
    settings = prices.load_billing(tmp_path / "billing.json")
    assert settings.status == "defaults" and dict(settings.by_kind) == prices.DEFAULT_BILLING
    assert prices.BILLING_STATS["defaults"] == before + 1
    assert prices.load_billing(env={}).status == "defaults"


def test_a_valid_billing_file_is_merged_over_the_defaults(tmp_path):
    path = tmp_path / "billing.json"
    path.write_text(json.dumps({"version": 1, "billing": {"antigravity": "credits", "codex": "api"}}), encoding="utf-8")
    settings = prices.load_billing(path)
    assert settings.status == "file"
    assert prices.billing_for("antigravity", settings) == "credits" and prices.billing_for("codex", settings) == "api"
    assert prices.billing_for("claude-code", settings) == "subscription"


@pytest.mark.parametrize("doc", [
    {"version": 2, "billing": {}}, {"version": True, "billing": {}}, {"billing": {}}, {"version": 1, "billing": []},
    {"version": 1, "billing": {"antigravity": "free"}}, {"version": 1, "billing": {"cursor": "api"}},
    {"version": 1, "billing": {"other": "api"}}, {"version": 1, "billing": {}, "extra": 1}, [], "api",
])
def test_an_invalid_billing_file_gives_the_defaults_and_is_counted(tmp_path, doc):
    path = tmp_path / "billing.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    before = prices.BILLING_STATS["invalid"]
    settings = prices.load_billing(path)
    assert settings.status == "invalid" and dict(settings.by_kind) == prices.DEFAULT_BILLING
    assert prices.BILLING_STATS["invalid"] == before + 1


def test_unparseable_or_huge_billing_files_give_the_defaults(tmp_path):
    for raw in (b"{", b"\xff", b'{"version": 1, "billing": {"antigravity": NaN}}', b" " * (20 * 1024)):
        path = tmp_path / "billing.json"
        path.write_bytes(raw)
        assert prices.load_billing(path).status == "invalid"
    folder = tmp_path / "dir"
    folder.mkdir()
    assert prices.load_billing(folder).status == "invalid"


def test_the_billing_file_lives_in_the_private_store_folder():
    path = prices.billing_path({"LOCALAPPDATA": "C:\\L"})
    assert path.parts[-3:] == ("MissionControl", "agents", "billing.json")
    assert prices.billing_path({}) is None


# --- Claude: the 1-hour cache-write split in the transcript adapter --------------------------------------------------------
def test_the_claude_adapter_keeps_the_1_hour_cache_write_share(tmp_path):
    root = tmp_path / "claude"
    usage_block = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 7,
                   "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 200}}
    bad_block = {**usage_block, "cache_creation": {"ephemeral_1h_input_tokens": 999}}  # more than the total: dropped
    records = [fx.assistant(1, 1, "m1", use=usage_block), fx.assistant(2, 2, "m2", use=bad_block),
               fx.assistant(3, 3, "m3", use={"input_tokens": 1, "output_tokens": 1})]
    fx.write_jsonl(fx.main_path(root, fx.SESSION), records)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(root, salt), store, force_flush=True)
        rows = {e["data"].get("native_request_id") or e["source"]["native_id"]: e["data"] for e in store.iter_events()
                if e["type"] == "usage"}
    one_hour = sorted(d.get("cache_write_1h") for d in rows.values() if "cache_write_1h" in d)
    assert one_hour == [200]
    priced = [price_usage({**d, "model": "claude-opus-5-5"}, TS, kind="claude-code") for d in rows.values()]
    assert all(p.cost_basis == "estimated:2026-11-17.1" for p in priced)
