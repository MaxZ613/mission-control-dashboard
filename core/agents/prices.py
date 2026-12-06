"""Token counts -> an estimated cost, at READ time, from the price table the user gave (core/agents/prices.json).

The table's only source is docs/v3-prices-input.md. A model, a period or a kind of token the table does not price is
"unknown", never guessed and never partly priced. Pricing happens when the store is READ, not when events are ingested:
the store is append-only and stays price-free (every usage event says cost_basis "unknown"), so a corrected table re-prices
all history without a rebuild, and each request is priced at its OWN time (history never changes when a price changes).

    price_usage(data, ts, kind=...) -> Price(cost_usd, cost_basis)     pure, no I/O after loading, never raises
    load_table(path=None) -> PriceTable                                 validated; any problem raises PriceTableError
    load_billing(path=None) -> BillingSettings                          %LOCALAPPDATA%\\MissionControl\\agents\\billing.json
    billing_for(kind, settings=None) -> "subscription" | "api" | "credits" | None   pure

Tiers: a request's prompt is input + cache_read + cache_write (that request's own tokens); the first tier whose prompt_up_to
is at least that prompt applies (so exactly 200,000 is still the lower tier of Gemini 3.1 Pro). Dates: calendar days in
Pacific time (America/Los_Angeles, PST/PDT; the user's decision, 2026-11-17), both ends inclusive: a valid_to day ends at
midnight Pacific, so a request at 2026-12-01T07:59Z (23:59 PST on 30 November) still has November's price. Thinking tokens, when a source reports them apart from output, are priced as output. Claude cache
writes: the 1-hour part (usage.cache_write_1h) at the 1-hour price, the rest at the 5-minute price; a model with a single
cache-write price (Gemini) uses it for both. Region: the table is the Global region; Non-global is not supported (the input
says only "about 10 % higher", which is not a price). Images (A8): a tier's "image" price is USD per image (not per
`per_tokens`); a usage event's `images` count is priced at it (Antigravity's generate_image on imagen-3.0-generate-002,
$0.04 per successful image, the user's decision 2026-11-17). An image model's tier needs only that price.
"""

import json
import math
import os
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from . import schema

DEFAULT_TABLE = Path(__file__).with_name("prices.json")
UNKNOWN = "unknown"
PRICE_KEYS = ("input", "output", "cache_read", "cache_write", "cache_write_5m", "cache_write_1h")
IMAGE_KEY = "image"  # A8: USD per image
_DAY_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VERSION_RX = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{1,4}$")
_TOP_KEYS = {"schema", "table_version", "source", "currency", "per_tokens", "region", "notes", "models"}
_PERIOD_KEYS = {"valid_from", "valid_to", "tiers", "verified", "unverified", "id_verified"}
_TIER_KEYS = {"prompt_up_to", *PRICE_KEYS, IMAGE_KEY}
MAX_TABLE_BYTES = 256 * 1024
MAX_COUNT = schema.MAX_COUNT


class PriceTableError(ValueError):
    """The price table is not valid. The message names the place and the rule, never a value."""


@dataclass(frozen=True)
class Price:
    cost_usd: float | None  # None when unknown
    cost_basis: str  # "estimated:<table_version>" or "unknown"


@dataclass(frozen=True)
class Tier:
    prompt_up_to: int | None  # None: no upper bound (the last tier)
    prices: Mapping  # price key -> Decimal USD per `per_tokens` tokens; a key that is absent is not priced


@dataclass(frozen=True)
class Period:
    valid_from: str | None  # "YYYY-MM-DD", inclusive
    valid_to: str | None  # inclusive
    tiers: tuple


@dataclass(frozen=True)
class PriceTable:
    table_version: str
    per_tokens: int
    models: Mapping  # model -> tuple[Period, ...], sorted, non-overlapping

    @property
    def cost_basis(self) -> str:
        return f"estimated:{self.table_version}"


UNKNOWN_PRICE = Price(None, UNKNOWN)


# --- loading and validation (fails closed) -------------------------------------------------------------------------------
def _fail(where: str, rule: str):
    raise PriceTableError(f"{where}: {rule}")


def _day(value, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _DAY_RX.fullmatch(value):
        _fail(where, "not a YYYY-MM-DD date or null")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        _fail(where, "not a real date")
    return value


def _price(value, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 10_000:
        _fail(where, "not a price (a finite number from 0 to 10000)")
    return Decimal(str(value))


def _tiers(raw, where: str) -> tuple:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 8:
        _fail(where, "tiers must be a list of 1 to 8 tiers")
    tiers, last = [], 0
    for i, tier in enumerate(raw):
        here = f"{where}.tiers[{i}]"
        if not isinstance(tier, dict) or set(tier) - _TIER_KEYS or "prompt_up_to" not in tier:
            _fail(here, "unknown or missing keys")
        bound = tier["prompt_up_to"]
        if bound is None:
            if i != len(raw) - 1:
                _fail(here, "only the last tier may be unbounded")
        elif type(bound) is not int or bound <= last or bound > MAX_COUNT:
            _fail(here, "prompt_up_to must be an integer above the previous tier's")
        elif i == len(raw) - 1:
            _fail(here, "the last tier must be unbounded")
        last = bound or last
        prices = {k: _price(tier[k], f"{here}.{k}") for k in (*PRICE_KEYS, IMAGE_KEY) if k in tier}
        if ("input" not in prices or "output" not in prices) and set(prices) != {IMAGE_KEY}:
            _fail(here, "input and output prices are required (or only an image price, for an image model)")
        if "cache_write" in prices and ({"cache_write_5m", "cache_write_1h"} & set(prices)):
            _fail(here, "a single cache_write price or the 5m/1h pair, not both")
        tiers.append(Tier(bound, dict(prices)))
    return tuple(tiers)


def validate_table(doc) -> PriceTable:
    if not isinstance(doc, dict) or set(doc) - _TOP_KEYS:
        _fail("table", "not an object, or unknown keys")
    if doc.get("schema") != 1:
        _fail("schema", "must be 1")
    version = doc.get("table_version")
    if not isinstance(version, str) or not _VERSION_RX.fullmatch(version) \
            or not schema.COST_BASIS_RX.fullmatch(f"estimated:{version}"):
        _fail("table_version", "must look like 2026-11-16.1")
    if doc.get("currency") != "USD" or doc.get("per_tokens") != 1_000_000 or doc.get("region") != "global":
        _fail("table", "currency must be USD, per_tokens 1000000, region global")
    models = doc.get("models")
    if not isinstance(models, dict) or not models:
        _fail("models", "must be a non-empty object")
    out = {}
    for model, periods in models.items():
        if not isinstance(model, str) or model == schema.OTHER or not schema.MODEL_RX.fullmatch(model):
            _fail("models", "a model name that is not model-shaped")
        if not isinstance(periods, list) or not 1 <= len(periods) <= 32:
            _fail(f"models.{model}", "must be a list of 1 to 32 periods")
        parsed = []
        for i, period in enumerate(periods):
            where = f"models.{model}[{i}]"
            if not isinstance(period, dict) or set(period) - _PERIOD_KEYS or "tiers" not in period:
                _fail(where, "unknown or missing keys")
            start = _day(period.get("valid_from"), f"{where}.valid_from")
            end = _day(period.get("valid_to"), f"{where}.valid_to")
            if start and end and start > end:
                _fail(where, "valid_from is after valid_to")
            parsed.append(Period(start, end, _tiers(period["tiers"], where)))
        parsed.sort(key=lambda p: p.valid_from or "")
        for a, b in zip(parsed, parsed[1:]):  # sorted by start: each period must end before the next one starts
            if a.valid_to is None or b.valid_from is None or a.valid_to >= b.valid_from:
                _fail(f"models.{model}", "periods overlap")
        out[model] = tuple(parsed)
    return PriceTable(version, 1_000_000, out)


def load_table(path: Path | None = None) -> PriceTable:
    """The shipped prices.json by default. Any problem (missing, too big, not JSON, not valid) raises PriceTableError."""
    path = Path(path) if path is not None else DEFAULT_TABLE
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise PriceTableError(f"table: cannot be read ({type(error).__name__})") from None
    if len(raw) > MAX_TABLE_BYTES:
        _fail("table", "too big")
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject)
    except (ValueError, RecursionError):
        raise PriceTableError("table: not valid JSON") from None
    return validate_table(doc)


def _reject(_name):
    raise ValueError("non-finite number")


_DEFAULT: list = []  # [PriceTable | None] once loaded (None: the shipped table is invalid, so everything is unknown)


def default_table() -> PriceTable | None:
    if not _DEFAULT:
        try:
            _DEFAULT.append(load_table())
        except PriceTableError:
            _DEFAULT.append(None)  # fail closed: no prices at all rather than wrong ones
    return _DEFAULT[0]


# --- pricing (pure) ------------------------------------------------------------------------------------------------------
def _count(data: Mapping, key: str, required: bool) -> int | None:
    """A token count, or None when it is missing (and required), or not a non-negative integer."""
    if key not in data or data[key] is None:
        return None if required else 0
    value = data[key]
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        return None
    return value


PRICE_ZONE = "America/Los_Angeles"  # price change dates cut over at midnight Pacific time (the user, 2026-11-17)
_ZONE: list = []  # [ZoneInfo | None] once looked up (None: no tz database, so the fixed US rule is used)


def _zone():
    if not _ZONE:
        try:
            from zoneinfo import ZoneInfo  # tzdata is in the venv (pulled in by pandas / python-dateutil), not pinned
            _ZONE.append(ZoneInfo(PRICE_ZONE))
        except Exception:  # ZoneInfoNotFoundError, or a broken tz database: fall back to the rule below
            _ZONE.append(None)
    return _ZONE[0]


def _nth_sunday(year: int, month: int, n: int) -> int:
    first = datetime(year, month, 1).weekday()  # Monday 0 ... Sunday 6
    return 1 + (6 - first) % 7 + 7 * (n - 1)


def us_pacific_offset(moment: datetime) -> timedelta:
    """The Pacific UTC offset at an aware moment by the US rule in force since 2007 (daylight time from the second Sunday
    in March at 02:00 PST to the first Sunday in November at 02:00 PDT). The fallback when there is no tz database."""
    utc = moment.astimezone(timezone.utc).replace(tzinfo=None)
    year = utc.year
    start = datetime(year, 3, _nth_sunday(year, 3, 2), 10)  # 02:00 PST = 10:00 UTC
    end = datetime(year, 11, _nth_sunday(year, 11, 1), 9)  # 02:00 PDT = 09:00 UTC
    return timedelta(hours=-7) if start <= utc < end else timedelta(hours=-8)


def pacific_day(moment: datetime) -> str:
    """The Pacific calendar day (YYYY-MM-DD) of an aware moment."""
    zone = _zone()
    if zone is not None:
        return moment.astimezone(zone).strftime("%Y-%m-%d")
    return (moment.astimezone(timezone.utc) + us_pacific_offset(moment)).strftime("%Y-%m-%d")


def _price_day(ts) -> str | None:
    """The Pacific day a source timestamp falls on, or None for anything that is not an aware ISO time."""
    if not isinstance(ts, str) or len(ts) > 40:
        return None
    try:
        moment = datetime.fromisoformat(ts)  # also refuses 2026-02-30, which the shape alone would accept
    except ValueError:
        return None
    if moment.tzinfo is None:  # a time without a zone is not a moment: refuse rather than assume
        return None
    try:
        return pacific_day(moment)
    except (OverflowError, ValueError):  # year 1 or 9999 moved across a day boundary
        return None


def _period(periods: tuple, day: str) -> Period | None:
    for period in periods:
        if (period.valid_from is None or day >= period.valid_from) and (period.valid_to is None or day <= period.valid_to):
            return period
    return None


def _tier(tiers: tuple, prompt: int) -> Tier:
    for tier in tiers:
        if tier.prompt_up_to is None or prompt <= tier.prompt_up_to:
            return tier
    return tiers[-1]  # unreachable for a validated table (the last tier is unbounded)


def price_usage(data: Mapping, ts: str, *, kind: str, table: PriceTable | None = None) -> Price:
    """The cost of one stored usage event's `data` at its own `ts`. Never raises: anything odd is Price(None, "unknown").

    `kind` is the agent kind ("claude-code", "antigravity", ...). Prices belong to the model, whoever ran it, so the kind
    only has to be a known agent kind; the billing label per source comes from billing_for(kind)."""
    try:
        return _price_usage(data, ts, kind, table)
    except Exception:  # defence in depth: the contract is "never raises"
        return UNKNOWN_PRICE


# the request type the table prices (absent = standard: Antigravity and older Claude events do not report it)
STANDARD_REQUEST = {"speed": "standard", "service_tier": "standard", "inference_geo": "global"}


def _price_usage(data, ts, kind, table) -> Price:
    table = table if table is not None else default_table()
    if table is None or not isinstance(data, Mapping) or not isinstance(kind, str) or kind not in schema.AGENT_KINDS \
            or kind == schema.OTHER:
        return UNKNOWN_PRICE
    model = data.get("model")
    if not isinstance(model, str) or model not in table.models:
        return UNKNOWN_PRICE  # includes "other": a model the source did not report, or one that is not model-shaped
    if any(data.get(k) not in (None, standard) for k, standard in STANDARD_REQUEST.items()):
        return UNKNOWN_PRICE  # fast mode, a priority tier, a regional endpoint, or "other": never at the standard rate (S7)
    day = _price_day(ts)
    if day is None:
        return UNKNOWN_PRICE
    counts = {k: _count(data, k, required=True) for k in ("input", "output", "cache_read", "cache_write")}
    counts["thinking"] = _count(data, "thinking", required=False)
    counts["cache_write_1h"] = _count(data, "cache_write_1h", required=False)
    counts["images"] = _count(data, "images", required=False)
    if counts["images"] is not None and counts["images"] > schema.MAX_IMAGES:  # (review) the schema's bound: a planted
        counts["images"] = None  # count past it is unknown, never priced (10**7 images would read $400,000)
    if any(v is None for v in counts.values()) or counts["cache_write_1h"] > counts["cache_write"]:
        return UNKNOWN_PRICE
    period = _period(table.models[model], day)
    if period is None:
        return UNKNOWN_PRICE
    tier = _tier(period.tiers, counts["input"] + counts["cache_read"] + counts["cache_write"])
    p = tier.prices
    one_hour = counts["cache_write_1h"]
    five_min = counts["cache_write"] - one_hour
    parts = [(counts["input"], "input"), (counts["output"] + counts["thinking"], "output"), (counts["cache_read"], "cache_read")]
    if "cache_write" in p:
        parts.append((counts["cache_write"], "cache_write"))
    else:
        parts += [(five_min, "cache_write_5m"), (one_hour, "cache_write_1h")]
    total = Decimal(0)
    for tokens, key in parts:
        if tokens:
            if key not in p:
                return UNKNOWN_PRICE  # tokens of a kind the table does not price: unknown, never a partial price
            total += Decimal(tokens) * p[key]
    total /= Decimal(table.per_tokens)
    if counts["images"]:
        if IMAGE_KEY not in p:
            return UNKNOWN_PRICE  # images of a model the table prices per token only: unknown, never partly priced
        total += Decimal(counts["images"]) * p[IMAGE_KEY]
    return Price(float(total), table.cost_basis)


# --- per-source billing -----------------------------------------------------------------------------------------------------
BILLING_FILE = "billing.json"
DEFAULT_BILLING = {"claude-code": "subscription", "antigravity": "api",  # docs/v3-prices-input.md, "Billing per source"
                   "claude-code-3p": "api"}  # A3d: the enterprise install pays per use (its API key)
MAX_BILLING_BYTES = 16 * 1024


# The assumed Antigravity models (the user's answer, A6 add-on): no allowed file states the model of a top-level
# conversation, and a subagent's model only as a tier its parent's invoke_subagent call names. Every value is a key of the
# price table; billing.json may override each one (assumed_models.antigravity).
DEFAULT_ASSUMED = {"antigravity": {
    "orchestrator": "gemini-3.1-pro-preview",  # a top-level conversation that spawned subagents
    "solo": "gemini-3.8-flash",  # a top-level conversation without subagents (less important work)
    "subagent_default": "gemini-3.8-flash",  # a subagent whose call states no tier, unless by_role maps its type
    "by_role": {},  # subagent_type -> model; empty by default (the user's note: most research subagents ran as flash)
    "tiers": {"pro": "gemini-3.1-pro-preview", "flash": "gemini-3.8-flash", "flash_lite": "gemini-3.5-flash-lite"},
}}
RUN_CLASSES = frozenset({"orchestrator", "solo", "subagent"})


@dataclass(frozen=True)
class BillingSettings:
    by_kind: Mapping  # agent kind -> billing
    status: str  # "defaults" (no file) | "file" (a valid file, merged over the defaults) | "invalid" (defaults used)
    assumed: Mapping = field(default_factory=lambda: DEFAULT_ASSUMED)  # see DEFAULT_ASSUMED


DEFAULT_SETTINGS = BillingSettings(dict(DEFAULT_BILLING), "defaults")
BILLING_STATS: Counter = Counter()  # loads by outcome: defaults, file, invalid (numbers only, for health and tests)


def billing_path(env=None) -> Path | None:
    env = os.environ if env is None else env
    base = env.get("LOCALAPPDATA")
    return Path(base) / "MissionControl" / "agents" / BILLING_FILE if base else None


def validate_billing(doc) -> dict:
    """{"version": 1, "billing": {"<agent kind>": "subscription" | "api" | "credits", ...}}. Raises ValueError otherwise."""
    if not isinstance(doc, dict) or not {"version", "billing"} <= set(doc) <= {"version", "billing", "assumed_models"} \
            or doc["version"] != 1 or type(doc["version"]) is not int:
        raise ValueError("billing: needs exactly version 1 and billing (and optionally assumed_models)")
    billing = doc["billing"]
    if not isinstance(billing, dict) or len(billing) > 16:
        raise ValueError("billing: not an object")
    for kind, value in billing.items():
        if kind not in schema.AGENT_KINDS or kind == schema.OTHER or value not in schema.BILLING:
            raise ValueError("billing: an unknown agent kind or billing value")
    return dict(billing)


def validate_assumed(raw, table=None) -> dict:
    """assumed_models over DEFAULT_ASSUMED, entry by entry: an entry whose model is not a key of the price table, or whose
    role is not a known subagent type, is dropped (the default stays) and counted. Never raises."""
    table = table if table is not None else default_table()
    known = set(table.models) if table is not None else set()
    out = {"antigravity": {**DEFAULT_ASSUMED["antigravity"], "by_role": dict(DEFAULT_ASSUMED["antigravity"]["by_role"]),
                           "tiers": dict(DEFAULT_ASSUMED["antigravity"]["tiers"])}}
    if raw is None:
        return out
    if not isinstance(raw, dict) or set(raw) - {"antigravity"} or not isinstance(raw.get("antigravity", {}), dict):
        BILLING_STATS["assumed_invalid"] += 1
        return out
    mine, target = raw.get("antigravity", {}), out["antigravity"]
    for key, value in mine.items():
        if key in ("orchestrator", "solo", "subagent_default"):
            if isinstance(value, str) and value in known:
                target[key] = value
            else:
                BILLING_STATS["assumed_invalid"] += 1
        elif key in ("by_role", "tiers") and isinstance(value, dict):
            names = (schema.SUBAGENT_TYPES - {schema.OTHER}) if key == "by_role" else {"pro", "flash", "flash_lite"}
            for name, model in list(value.items())[:64]:
                if name in names and isinstance(model, str) and model in known:
                    target[key][name] = model
                else:
                    BILLING_STATS["assumed_invalid"] += 1
        else:
            BILLING_STATS["assumed_invalid"] += 1
    return out


def load_billing(path: Path | None = None, env=None) -> BillingSettings:
    """The billing settings file, merged over the defaults. Missing -> defaults; invalid -> defaults (counted). Never raises."""
    path = Path(path) if path is not None else billing_path(env)
    if path is None:
        BILLING_STATS["defaults"] += 1
        return DEFAULT_SETTINGS
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        BILLING_STATS["defaults"] += 1
        return DEFAULT_SETTINGS
    except OSError:
        BILLING_STATS["invalid"] += 1
        return BillingSettings(dict(DEFAULT_BILLING), "invalid")
    try:
        if len(raw) > MAX_BILLING_BYTES:
            raise ValueError("too big")
        merged = {**DEFAULT_BILLING, **validate_billing(json.loads(raw.decode("utf-8"), parse_constant=_reject))}
    except (ValueError, RecursionError):
        BILLING_STATS["invalid"] += 1
        return BillingSettings(dict(DEFAULT_BILLING), "invalid")
    BILLING_STATS["file"] += 1
    return BillingSettings(merged, "file", validate_assumed(json.loads(raw.decode("utf-8")).get("assumed_models")))


def billing_for(kind: str, settings: BillingSettings | None = None) -> str | None:
    """How a source is billed: the settings' value, else the default; None for a kind with no billing known."""
    settings = settings if settings is not None else DEFAULT_SETTINGS
    value = settings.by_kind.get(kind) if isinstance(kind, str) else None
    return value if value in schema.BILLING else None


# --- A6 add-on: Antigravity usage in its run's context -------------------------------------------------------------------
PRICING_STATS: Counter = Counter()  # numbers only: subagent_without_parent, assumed, tier, real, no_context


def price_usage_in_context(data: Mapping, ts: str, *, kind: str, run_class: str | None, chain=(),
                           table: PriceTable | None = None, settings: BillingSettings | None = None) -> Price:
    """price_usage, plus an assumed model for Antigravity usage whose model the source did not report ("other").

    run_class: "orchestrator" (a top-level conversation with subagents), "solo" (top-level, none), or "subagent"; the reader
    works it out from the run links at READ time, so a solo conversation that spawns its first subagent later re-prices
    as an orchestrator. chain: the run.started data of the run, then of its parent, ... up to the top level (None where a
    run has none); it carries subagent_type and model_tier. Precedence: a real model id (always wins) -> a tier the parent's
    invoke_subagent call states, mapped by the settings ("estimated-tier:<ver>"; "inherit" walks up the chain) -> the
    assumption for the run's place ("estimated-assumed:<ver>"). Never raises."""
    try:
        if kind != AGENT_KIND_ANTIGRAVITY or not isinstance(data, Mapping) or data.get("model") != schema.OTHER:
            return price_usage(data, ts, kind=kind, table=table)  # a real model always wins
        table = table if table is not None else default_table()
        if table is None:
            return UNKNOWN_PRICE
        settings = settings if settings is not None else DEFAULT_SETTINGS
        model, basis = _assumed_model(run_class, tuple(chain or ())[:MAX_CHAIN], settings.assumed["antigravity"])
        if model is None:
            PRICING_STATS["no_context"] += 1
            return UNKNOWN_PRICE
        price = price_usage({**data, "model": model}, ts, kind=kind, table=table)
        if price.cost_usd is None:
            return price
        PRICING_STATS[basis] += 1
        return Price(price.cost_usd, f"estimated-{basis}:{table.table_version}")
    except Exception:  # defence in depth: never raises, like price_usage
        return UNKNOWN_PRICE


AGENT_KIND_ANTIGRAVITY = "antigravity"
MAX_CHAIN = 32


def _assumed_model(run_class, chain: tuple, cfg: Mapping) -> tuple[str | None, str]:
    first = chain[0] if chain and isinstance(chain[0], Mapping) else {}
    is_subagent = run_class == "subagent" or first.get("subagent_type") is not None or first.get("model_tier") is not None
    if not is_subagent:
        if run_class in ("orchestrator", "solo"):
            return cfg[run_class], "assumed"
        return None, "assumed"
    if run_class != "subagent":
        PRICING_STATS["subagent_without_parent"] += 1  # it says it is a subagent, the links found no parent
        chain = chain[:1]
    for i, started in enumerate(chain):
        started = started if isinstance(started, Mapping) else {}
        tier = started.get("model_tier")
        if tier in cfg["tiers"]:
            return cfg["tiers"][tier], "tier"
        if tier == "inherit" and i + 1 < len(chain):
            if i + 1 == len(chain) - 1:
                return cfg["orchestrator"], "assumed"  # inherited from the top level: it spawned a subagent, so it orchestrates
            continue
        # no stated tier (or "other", or nothing above to inherit from): this run's role, else the subagent default
        return cfg["by_role"].get(started.get("subagent_type")) or cfg["subagent_default"], "assumed"
    return cfg["subagent_default"], "assumed"


def antigravity_contexts(events) -> dict:
    """{run_id: (run_class, chain)} for the Antigravity runs among the events, from their links (what a reader has): a run
    with a parent link is a subagent; a top-level run that is some run's parent is an orchestrator, else solo."""
    parent, started = {}, {}
    for event in events:
        if event.get("agent", {}).get("kind") != AGENT_KIND_ANTIGRAVITY:
            continue
        run = event["run_id"]
        if event.get("parent_run_id") and run not in parent:
            parent[run] = event["parent_run_id"]
        if event["type"] == "run.started":
            started.setdefault(run, {}).update({k: v for k, v in event["data"].items() if v is not None})
        else:
            started.setdefault(run, started.get(run, {}))
    has_children = set(parent.values())
    out = {}
    for run in started:
        chain, node, seen = [], run, set()
        while node is not None and node not in seen and len(chain) < MAX_CHAIN:
            seen.add(node)
            chain.append(started.get(node))
            node = parent.get(node)
        run_class = "subagent" if run in parent else ("orchestrator" if run in has_children else "solo")
        out[run] = (run_class, tuple(chain))
    return out


def assumed_model(run_class, chain=(), settings: BillingSettings | None = None) -> tuple[str | None, str]:
    """(model, "tier" | "assumed") that price_usage_in_context would use for Antigravity usage with no reported model."""
    settings = settings if settings is not None else DEFAULT_SETTINGS
    return _assumed_model(run_class, tuple(chain or ())[:MAX_CHAIN], settings.assumed["antigravity"])
