#!/usr/bin/env python
"""Dry run of the Claude transcript and Antigravity adapters: reads into an in-memory store and prints COUNTS only.

    .venv\\Scripts\\python tools\\agents_dry_run.py                 # synthetic fixture trees built in a temp folder (default)
    .venv\\Scripts\\python tools\\agents_dry_run.py --real          # reads ~/.claude/projects and ~/.gemini/antigravity
    .venv\\Scripts\\python tools\\agents_dry_run.py --real --source antigravity      # only Antigravity
    .venv\\Scripts\\python tools\\agents_dry_run.py --real --claude-dir DIR --antigravity-dir DIR   # other folders (tests)

Antigravity (A6): runs, steps by type, usage requests and tokens by model, "other" values per field, unknown step types
(enum-shaped names only) and the summaries DB counts. Priced totals per model use core/agents/prices.py at each request's
own time; a model is named only if the price table lists it (anything else is counted as "unpriced").

Nothing is ever written outside the temp folder of the synthetic run (which is deleted), no store file is created
(the store is ':memory:'), and nothing but numbers and fixed labels is printed. Before printing, the tool checks the
store: no string column may contain an '@' or a path separator, no event may carry a content (C) field, and every
event must pass the schema validator. If a check fails the tool says how many violations and exits with 1.

--real is required to read anything under ~/.claude. Step A1 of stage 3 did NOT run it: the owner runs it.
"""

import argparse
import importlib.util
import json
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import projections, schema  # noqa: E402
from core.agents import prices  # noqa: E402
from core.agents.adapters.antigravity import AntigravitySummariesAdapter, AntigravityTranscriptAdapter  # noqa: E402
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter  # noqa: E402
from core.agents.ingest import ingest_once  # noqa: E402
from core.agents.salt import Salt  # noqa: E402
from core.agents.store import Store  # noqa: E402


def load_fixtures():
    spec = importlib.util.spec_from_file_location("agents_fixtures", ROOT / "tests" / "agents_fixtures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_antigravity_fixtures():
    sys.modules.setdefault("agents_fixtures", load_fixtures())  # the Antigravity fixtures import it by name
    spec = importlib.util.spec_from_file_location("agents_antigravity_fixtures",
                                                  ROOT / "tests" / "agents_antigravity_fixtures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def priced_totals(events: list[dict]) -> dict[str, dict]:
    """{label: {requests, tokens..., cost_usd, unknown}} over usage events, each priced at its own ts. The label is
    "<agent kind>:<model>" only when the price table lists the model, else "<agent kind>:unpriced": no name from the data
    is ever printed."""
    table = prices.default_table()
    known = set(table.models) if table else set()
    contexts = prices.antigravity_contexts(events)  # A6 add-on: Antigravity's model is assumed or tier-mapped by run
    out: dict[str, dict] = {}
    for event in events:
        if event["type"] != "usage":
            continue
        data = event["data"]
        kind = event["agent"]["kind"]
        label = f"{kind}:{data['model'] if data['model'] in known else 'unpriced'}"
        if kind == "antigravity" and data["model"] == schema.OTHER:
            run_class, chain = contexts.get(event["run_id"], (None, ()))
            model, basis = prices.assumed_model(run_class, chain)
            label = f"antigravity:{basis}:{model}" if model in known else "antigravity:unpriced"
        row = out.setdefault(label, {"requests": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                                     "cost_usd": 0.0, "unknown": 0})
        row["requests"] += 1
        for key in ("input", "output", "cache_read", "cache_write"):
            row[key] += data.get(key, 0)
        if kind == "antigravity":
            run_class, chain = contexts.get(event["run_id"], (None, ()))
            price = prices.price_usage_in_context(data, event["ts"], kind=kind, run_class=run_class, chain=chain,
                                                  table=table)
        else:
            price = prices.price_usage(data, event["ts"], kind=kind, table=table)
        rows = [row]
        if kind == "antigravity" and chain and isinstance(chain[0], dict) \
                and chain[0].get("subagent_type") == "image-generator":
            # a subset of the rows above, not added to them: its text usage and (A8) its billed images
            sub = out.setdefault(IMAGE_GENERATOR_LABEL, {"requests": 0, "input": 0, "output": 0, "cache_read": 0,
                                                         "cache_write": 0, "cost_usd": 0.0, "unknown": 0})
            sub["requests"] += 1
            for key in ("input", "output", "cache_read", "cache_write"):
                sub[key] += data.get(key, 0)
            rows.append(sub)
        for r in rows:
            if price.cost_usd is None:
                r["unknown"] += 1
            else:
                r["cost_usd"] += price.cost_usd
    return out


IMAGE_GENERATOR_LABEL = "antigravity:image-generator[subset of the rows above: text and images]"


def format_priced(priced: dict) -> str:
    if not priced:
        return "priced: none"
    return "priced: " + "; ".join(
        f"{label} requests={r['requests']} input={r['input']} output={r['output']} cache_read={r['cache_read']} "
        f"cache_write={r['cache_write']} cost_usd={r['cost_usd']:.4f} unknown={r['unknown']}"
        for label, r in sorted(priced.items()))


def dry_run_antigravity(root: Path, *, salt: Salt | None = None) -> tuple[dict, dict, dict]:
    """Ingest an antigravity folder into a :memory: store: (counts, checks, priced totals); numbers and fixed labels only."""
    salt = salt or Salt(secrets.token_bytes(32))
    transcripts = AntigravityTranscriptAdapter(root, salt)
    with tempfile.TemporaryDirectory(prefix="agents-dry-run-copies-") as copies, Store(":memory:", salt) as store:
        # the DB copies go to a folder of this run's own, deleted at the end (the collector uses its private tmp folder)
        summaries = AntigravitySummariesAdapter(root, salt, sanitizer=transcripts.sanitizer, stats=transcripts.stats,
                                                copy_dir=Path(copies))
        ingest_once(transcripts, store)
        ingest_once(summaries, store)
        events = list(store.iter_events())
        counts = transcripts.stats.as_counts(transcripts.sanitizer)
        runs = projections.runs(events)
        counts["runs"] = len(runs)
        counts["subagent_runs"] = sum(1 for r in runs.values() if r.link == "subagent")
        counts["events_stored"] = len(events)
        counts["usage_stored"] = sum(1 for e in events if e["type"] == "usage")
        checks = check_store_clean(store._conn)
    return counts, checks, priced_totals(events)


def format_antigravity(counts: dict, checks: dict, priced: dict, real: bool) -> str:
    def group(prefix):
        return ", ".join(f"{k.split('.', 1)[1]}={v}" for k, v in counts.items() if k.startswith(prefix)) or "none"

    def keys(*names):
        return ", ".join(f"{k}={counts.get(k, 0)}" for k in names)
    lines = [f"antigravity dry run ({'real ~/.gemini/antigravity' if real else 'synthetic fixtures'}; counts only, nothing stored)",
             "source: " + keys("source_absent", "conversations", "files_seen", "files_read", "subagent_files", "db_absent",
                               "db_rows"),
             "lines: " + keys("lines", "malformed_lines", "oversized_lines"),
             "steps by type: " + group("steps."),
             "events by type: " + group("events."),
             "drift: " + keys("dropped_fields", "unknown_fields", "other_values", "redaction_hits", "invalid_numbers", "bad_ts",
                              "no_native_key", "usage_unreadable", "tokens_on_other_types", "db_missing_columns",
                              "db_extra_columns", "db_bad_rows", "db_busy", "db_too_large", "db_torn", "db_deferred", "db_refused",
                              "db_timeouts",
                              "copy_cleanup_failed", "usage_changed"),
             "other by field: " + group("other_by_field."),
             # a count only: an enum-shaped type name from the data is never printed (A6 review R3)
             "unknown step types: %d" % sum(v for k, v in counts.items() if k.startswith("unknown_types.")),
             "status inputs: " + keys("idle_without_transcript", "idle_last_step_not_done", "not_fully_idle",
                                      "model_unreported", "quiet_ends"),
             "errors: read_errors=%d, scope_violations=%d, record_errors=%d, db_errors=%d, subagent_errors=%d" % (
                 counts.get("read_errors", 0), counts.get("scope_violations", 0),
                 sum(v for k, v in counts.items() if k.startswith("record_errors.")),
                 sum(v for k, v in counts.items() if k.startswith("db_errors.")), counts.get("subagent_errors", 0)),
             "runs=%d, subagent_runs=%d, subagent_links=%d, usage_stored=%d" % (
                 counts["runs"], counts["subagent_runs"], counts.get("subagent_links", 0), counts["usage_stored"]),
             format_priced(priced),
             "store checks (all must be 0): " + ", ".join(f"{k}={v}" for k, v in checks.items())]
    return "\n".join(lines)


def check_store_clean(conn: sqlite3.Connection) -> dict[str, int]:
    """Violation counts (all must be 0): '@' in a string column, a path separator in a string column, a C field in an
    event, an event that fails the schema validator. Reads every table of the store; returns numbers only."""
    found = {"at_sign": 0, "path_separator": 0, "content_fields": 0, "invalid_events": 0}
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        for row in conn.execute(f"SELECT * FROM {table}"):  # noqa: S608 - table names come from sqlite_master
            for value in row:
                if isinstance(value, str):
                    found["at_sign"] += "@" in value
                    found["path_separator"] += ("/" in value) or ("\\" in value)
    for (body,) in conn.execute("SELECT body FROM events"):
        event = json.loads(body)
        data = event.get("data", {})
        found["content_fields"] += sum(1 for name in schema.c_fields(event["type"]) if name in data) \
            if event.get("type") in schema.DATA_FIELDS else 1
        try:
            schema.validate_event(event)
        except schema.SchemaError:
            found["invalid_events"] += 1
    return found


def dry_run(claude_dir: Path, *, salt: Salt | None = None) -> tuple[dict, dict]:
    """Ingest `claude_dir` into a :memory: store. Returns (counts, checks); both hold only integers."""
    salt = salt or Salt(secrets.token_bytes(32))
    adapter = ClaudeTranscriptAdapter(claude_dir, salt)
    with Store(":memory:", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        events = list(store.iter_events())
        counts = adapter.stats.as_counts(adapter.sanitizer)
        runs = projections.runs(events)
        counts["runs"] = len(runs)
        counts["subagent_runs"] = sum(1 for r in runs.values() if r.link == "subagent")
        counts["events_stored"] = len(events)
        counts["usage_stored"] = sum(1 for e in events if e["type"] == "usage")
        counts["usage_dedupe_savings"] = counts.get("events.usage", 0) - counts["usage_stored"]
        checks = check_store_clean(store._conn)
    return counts, checks


def claude_priced(claude_dir: Path) -> tuple[dict, dict]:
    salt = Salt(secrets.token_bytes(32))
    with Store(":memory:", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(claude_dir, salt), store, force_flush=True)
        events = list(store.iter_events())
        return priced_totals(events), model_counts(events)


# a stored Claude model id that the table lacks is printed only in this strict shape (a model name, never free text)
_CLAUDE_MODEL_RX = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+){0,6}")


def model_counts(events: list[dict]) -> dict:
    """Per stored model id: requests, priced, unknown; ids missing from the table; why requests were unknown."""
    table = prices.default_table()
    known = set(table.models) if table else set()
    by_model: dict[str, dict] = {}
    missing: dict[str, int] = {}
    reasons = {"model_not_in_table": 0, "non_standard_request": 0, "other": 0}
    for event in events:
        if event["type"] != "usage" or event["agent"]["kind"] != "claude-code":
            continue
        data = event["data"]
        model = data["model"]
        name = model if model in known else (model if _CLAUDE_MODEL_RX.fullmatch(model) else "other")
        row = by_model.setdefault(name, {"requests": 0, "priced": 0, "unknown": 0})
        row["requests"] += 1
        if model not in known:
            missing[name] = missing.get(name, 0) + 1
        cost = prices.price_usage(data, event["ts"], kind="claude-code", table=table).cost_usd
        if cost is not None:
            row["priced"] += 1
            continue
        row["unknown"] += 1
        if model not in known:
            reasons["model_not_in_table"] += 1
        elif any(data.get(k) not in (None, v) for k, v in prices.STANDARD_REQUEST.items()):
            reasons["non_standard_request"] += 1
        else:
            reasons["other"] += 1
    return {"by_model": by_model, "missing": missing, "unknown_reasons": reasons}


def format_models(models: dict) -> str:
    rows = "; ".join(f"{m} requests={r['requests']} priced={r['priced']} unknown={r['unknown']}"
                     for m, r in sorted(models["by_model"].items())) or "none"
    missing = ", ".join(f"{m}={n}" for m, n in sorted(models["missing"].items())) or "none"
    reasons = ", ".join(f"{k}={v}" for k, v in models["unknown_reasons"].items())
    return "\n".join((f"claude models: {rows}", f"claude models missing from the price table: {missing}",
                      f"claude unknown because: {reasons}"))


def build_synthetic(root: Path) -> Path:
    fx = load_fixtures()
    fx.build_tree(root)
    fx.write_jsonl(fx.main_path(root, fx.SESSION3), fx.canary_records(fx.SESSION3, 500))  # planted secrets, to prove redaction
    return root


def format_report(counts: dict, checks: dict, real: bool) -> str:
    lines = [f"agents dry run ({'real ~/.claude' if real else 'synthetic fixtures'}; counts only, nothing stored)"]
    groups = (("files", ("files_seen", "files_read", "unchanged_files")), ("lines", ("lines", "malformed_lines", "oversized_lines")))
    for label, keys in groups:
        lines.append(f"{label}: " + ", ".join(f"{k}={counts.get(k, 0)}" for k in keys))
    lines.append("records by type: " + ", ".join(f"{k.split('.', 1)[1]}={v}" for k, v in counts.items() if k.startswith("records.")))
    lines.append("events by type: " + ", ".join(f"{k.split('.', 1)[1]}={v}" for k, v in counts.items() if k.startswith("events.")))
    lines.append("drift: " + ", ".join(f"{k}={counts.get(k, 0)}" for k in (
        "unknown_records", "ignored_records", "dropped_fields", "other_values", "redaction_hits", "invalid_numbers", "bad_ts")))
    # per schema field name (constants from the adapter) and unknown record types by name only when record-type-shaped
    lines.append("other by field: " + (", ".join(f"{k.split('.', 1)[1]}={v}" for k, v in counts.items()
                                                 if k.startswith("other_by_field.")) or "none"))
    lines.append("unknown record types: " + (", ".join(f"{k.split('.', 1)[1]}={v}" for k, v in counts.items()
                                                       if k.startswith("unknown_types.")) or "none"))
    lines.append("errors: read_errors=%d, scope_violations=%d, record_errors=%d" % (
        counts.get("read_errors", 0), counts.get("scope_violations", 0),
        sum(v for k, v in counts.items() if k.startswith("record_errors."))))
    lines.append("runs=%d, subagent_runs=%d, subagent_links=%d" % (counts["runs"], counts["subagent_runs"], counts.get("subagent_links", 0)))
    lines.append("usage: built=%d, stored=%d, dedupe_savings=%d" % (counts.get("events.usage", 0), counts["usage_stored"], counts["usage_dedupe_savings"]))
    lines.append("store checks (all must be 0): " + ", ".join(f"{k}={v}" for k, v in checks.items()))
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--real", action="store_true", help="read the real ~/.claude/projects (read-only); needed for any real read")
    parser.add_argument("--claude-dir", help="with --real: use this .claude folder instead of ~/.claude")
    parser.add_argument("--antigravity-dir", help="with --real: use this folder instead of ~/.gemini/antigravity")
    parser.add_argument("--source", choices=("all", "claude", "antigravity"), default="all", help="which adapters to run")
    args = parser.parse_args(argv)
    if (args.claude_dir or args.antigravity_dir) and not args.real:
        parser.error("--claude-dir and --antigravity-dir only make sense with --real")
    scratch = None
    failed = False
    try:
        if args.real:
            claude_dir = Path(args.claude_dir) if args.claude_dir else Path.home() / ".claude"
            ag_dir = Path(args.antigravity_dir) if args.antigravity_dir else Path.home() / ".gemini" / "antigravity"
        else:
            scratch = Path(tempfile.mkdtemp(prefix="agents-dry-run-"))
            claude_dir = build_synthetic(scratch / "claude") if args.source != "antigravity" else None
            ag_dir = load_antigravity_fixtures().build_tree(scratch / "antigravity") if args.source != "claude" else None
        if args.source != "claude":
            ag_counts, ag_checks, ag_priced = dry_run_antigravity(ag_dir)
            print(format_antigravity(ag_counts, ag_checks, ag_priced, args.real))
            failed = any(ag_checks.values())
            if not args.real:  # the synthetic tree plants canaries: prove none of them reached the store
                agf = load_antigravity_fixtures()
                salt = Salt.fixed()
                with Store(":memory:", salt) as store:
                    ingest_once(AntigravityTranscriptAdapter(ag_dir, salt), store)
                    ingest_once(AntigravitySummariesAdapter(ag_dir, salt), store)
                    dump = "\n".join(body for (body,) in store._conn.execute("SELECT body FROM events"))
                leaked = sum(dump.count(marker) for marker in agf.MARKERS)
                print(f"antigravity planted canaries found in the store: {leaked}")
                failed = failed or bool(leaked)
            if args.source == "antigravity":
                return 1 if failed else 0
        counts, checks = dry_run(claude_dir)
        print(format_report(counts, checks, args.real))
        priced, models = claude_priced(claude_dir)
        print("claude " + format_priced(priced))
        print(format_models(models))
        if failed:
            return 1
        if not args.real:  # the synthetic tree plants canaries: prove none of them reached the store
            fx = load_fixtures()
            salt = Salt.fixed()
            adapter = ClaudeTranscriptAdapter(claude_dir, salt)
            with Store(":memory:", salt) as store:
                ingest_once(adapter, store, force_flush=True)
                dump = "\n".join(body for (body,) in store._conn.execute("SELECT body FROM events"))
            leaked = sum(dump.count(marker) for marker in fx.CANARY_MARKERS)
            print(f"planted canaries found in the store: {leaked}")
            if leaked:
                return 1
        return 0 if not any(checks.values()) else 1
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
