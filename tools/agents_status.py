"""Stage 5.1 C3: the board and your launches in one plain line (docs/v5-stage5-1-plan.md section 4; fe1-common.md "How an
agent checks on its launches").

    python tools/agents_status.py                              counts only
    python tools/agents_status.py --request <id> [--request <id>]   and the launches those requests became
    python tools/agents_status.py --wait-for <id> --timeout 3600     poll every 10 s until that request's launch ends
    python tools/agents_status.py --app [--api http://127.0.0.1:8000]   outside the sandbox: the app's own answers
    python tools/agents_status.py --list [--request <id>]   and the board's agents, one short table (wi-l)

Default: the collector's POST /ingest/status, signed with the ingest token (read like request_launch.py, from
MC_INGEST_TOKEN_FILE or %LOCALAPPDATA%\\MissionControl\\ingest-token, never printed), and the answer's proof checked. A
request id is the one request_launch.py printed: a capability you were handed. $CLAUDE_CODE_SESSION_ID is never sent.

--app: the dashboard server's /api/agents/attention, /live and /launches, signed with the app secret and proof-checked like
agents_soak.api_get. Launches are matched to you by the session id your requests CLAIMED (shown "by claim": anyone with
the ingest token can claim any session). Inside the sandbox the app secret at its usual path is a stale copy, so --app
fails there. (That is no protection: the real secret is reachable through the loopback admin share; 5.2 AS.)

--list (wi-l): asks the collector for its agent list ("list": true) and prints it after the counts line as a short table
(label, kind, status, minutes, reason); with --json the line carries "agents", the cleaned rows. A row's label is the
user's project label (or "#" + 6 hex) and a subagent's type word, never a title; every field is checked against a fixed
enum, an int range or a strict pattern, and a row with any field that fails is dropped. The proof covers the whole body,
rows included. Not with --app: the list is the collector's own (the app's answers name runs by the privacy level asked
and would need a second mapping to the same rows), so --app --list is refused (exit 2).

Output: one line of counts, then (with request ids) one "your launches:" line. --json prints one JSON line instead.
"needs you" is the server's total, the Agents page badge (approvals, input, failures, stuck runs, loops with a decision
card waiting and open launch requests; runs you hid left out). wi-n: working, waiting and idle are the page's Running now
header, "your turn" its Your turn list (finished, not seen: listed and counted on its own, never in "needs you"). With
--list each row also has `ref` (its index) and `parent` (the ref of its parent's row, or null when the parent is not listed; it may come
later in the list), and the table indents a child row under its parent's ref. 5.2 CM: with --json each row may also
carry `token` (an opaque row token for the desk's `--expect`: a keyed hash of the row's state, never its run id; a token
that fails its pattern drops the row), and the line carries `oldest` (the ref `--target oldest` resolves to, or null)
and `capabilities` (the desk commands the collector takes), when the collector sends them.
Exit codes: 0 ok, 2 bad arguments, 3 unverified or unreachable (or any other refusal), 4 unknown request id (the one
waited on; without --wait-for, every one asked), 5 --wait-for timed out, 6 the collector answered (verified) but refused for
now: rate limited (HTTP 429) or busy (HTTP 503 "busy"); try again shortly. 5.2 SX: only a VERIFIED answer is ever 6, so a
forged "rate limited" from a squatter on the port is still 3, and so is "shutting down" and the channel's unsigned 503 when
the status pool of one is held; --wait-for keeps polling through a 6 (backing off on 429) and exits 6 when its time runs
out on one. The route's "busy" is also its answer to any fault reading the board, so a 6 that keeps coming back is a lasting
fault: a caller retries a bounded number of times, never forever.
The default path needs only the stdlib and the project's stdlib-only signer (core/agents/hook_forward.py), so any Python
can run it; --app also imports core.agents (api, status_route) and tools/agents_soak.py, so it needs the project's venv."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import hook_forward  # noqa: E402  (stdlib only: the hooks' standalone signer)

ROUTE = "/ingest/status"
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HEX64_RX = re.compile(r"[0-9a-f]{64}")
# review R7: a squatter holding the (symmetric, shared) token could sign any words: only the routes' own words print
ERRORS = frozenset({"bad request", "rate limited", "shutting down", "busy", "launcher unavailable"})
OUTCOMES = frozenset({"success", "fail", "cancelled", "interrupted", "abandoned", "unknown"})  # schema.OUTCOME
VERDICTS = frozenset({"pass", "changes", "fail", "missing", "invalid"})  # schema.VERDICT
APP_ERROR = "--app failed: the dashboard server refused the request (signed, not 200)."
TOKEN_ENV = "MC_INGEST_TOKEN_FILE"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"  # read only by --app, to match claims; never sent anywhere
RESPONSE_HEADER = "X-MC-Auth-Response"
TIMEOUT_S = 20.0
POLL_S = 10.0
MAX_BACKOFF_S = 60.0  # second review L2: on 429 the wait doubles from POLL_S up to this, and resets after an answer
MAX_IDS = 8
MAX_ANSWER = 64 * 1024
EXIT_OK, EXIT_ARGS, EXIT_UNVERIFIED, EXIT_UNKNOWN, EXIT_TIMEOUT = 0, 2, 3, 4, 5
EXIT_RETRY = 6  # 5.2 SX: a verified refusal that waiting fixes: 429 rate limited, or 503 busy (status_route's own words)
APP_STALE = ("--app failed: the app secret here does not match the running app (inside the sandbox it is a stale copy); "
             "run without --app.")
KIND_WORDS = (("approval", "approval", "approvals"), ("input", "input", "input"), ("failed", "failed", "failed"),
              ("launch_request", "launch request", "launch requests"), ("stuck", "stuck", "stuck"),
              ("decision", "loop decision", "loop decisions"))  # wi-n: a loop's promotion card waiting
NEED_KINDS = tuple(k for k, _one, _many in KIND_WORDS)
STATES = ("open", "launched", "dismissed", "expired", "closed", "unknown")
LAUNCH_RECORD = ("listed", "ended", "unlisted")  # status_route.LAUNCH_RECORD
LABEL_RX = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # template ids and the other fixed labels
# wi-l: the agent rows (status_route's ROW_* enums, MAX_AGENT_ROWS and MAX_MINUTES: a test checks they match)
ROW_KINDS = ("claude", "gemini", "antigravity", "launch", "loop", "other")
ROW_STATUSES = ("needs_you", "working", "idle", "stuck", "your_turn")
ROW_STATUSES = ROW_STATUSES + ("done",)  # 5.3 E2b item 8: a session in the page's Finished fold (status_route's)
ROW_REASONS = ("approval", "input", "failure", "stuck", "request", "decision")
ROW_BACKGROUNDS = ("tests", "other")  # 5.2 BG: a row's background work (status_route.ROW_BACKGROUNDS; 5.2 FE: any row)
ROW_KEYS = frozenset({"label", "kind", "status", "minutes", "reason", "ref", "parent",
                      "background", "eta", "work_ended_at", "work_label", "family"})  # wi-n: + ref, parent; 5.2 BG:
# + background; 5.2 ETA: + eta; 5.2 BW: + work_ended_at, work_label; 5.2 FE: + family
# 5.2 CM: each row's desk `token` (core.agents.desk.TOKEN_RX: a test checks they match); a collector from before CM
# sends none, and its rows are printed without the key (the desk reads "no token on any row" as "no tokens yet")
TOKEN_RX = re.compile(r"[A-Za-z0-9_-]{1,40}")
CAPABILITIES = ("seen", "snooze", "focus", "open", "undo", "reply")  # the desk commands a collector may say it takes
# 5.2 FE: an idle session's helpers (core.agents.family.FAMILY_KEYS and MAX_FAMILY_RUNS: a test checks they match)
FAMILY_KEYS = ("helpers", "helpers_working", "tests_open", "next_due", "next_range", "over")
MAX_FAMILY_RUNS = 256
WORK_LABELS = ("tests", "other")  # 5.2 BW: what held a your_turn row back (status_route.served_work)
# 5.2 ETA: an idle "tests" row's estimate (core.agents.eta and status_route.served_eta: a test checks they match)
ETA_KEYS = ("started", "usual_s", "range_s", "runs", "scope", "recent", "progress")  # 5.2 TL: + scope, recent;
# 5.2 TP: + progress
ETA_OLD_KEYS = ETA_KEYS[:4]  # a collector from before TL: its estimate is kept with scope and recent null
ETA_TL_KEYS = ETA_KEYS[:6]  # 5.2 TP: a collector from before TP: its estimate is kept with progress null
PROGRESS_KEYS = ("done", "total", "failed", "run_s", "paced")  # 5.2 TP: core.agents.eta.PROGRESS_KEYS (a test
# checks they match)
MAX_TESTS = 10_000_000  # core.agents.eta.MAX_TESTS
ETA_SCOPES = ("suite", "focused")
ETA_MIN_RUNS, ETA_LAST_RUNS = 3, 8
MAX_ETA_S = 7 * 24 * 3600
TS_RX = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
BACKGROUND_WORDS = {"tests": "idle (tests running)", "other": "idle (background)"}  # the table's status cell
# 5.2 FE: a waiting or your_turn row's background, after its status ("your_turn (tests running)"); a working row's
# words stay "working" (the page shows only a ring there)
WORK_WORDS = {"tests": "tests running", "other": "background"}
CHILD_MARK = "↳"  # wi-n: "↳", before a child row's label in the table ("> " where the console can't print it)
MAX_ROWS = 30
MAX_MINUTES = 7 * 24 * 60
# a project label (the l: text), "#" + 6 hex, or a template id; then optionally a subagent's type word in brackets
ROW_LABEL_RX = re.compile(r"(?:#[0-9a-f]{6}|[A-Za-z0-9 _.-]{1,40})(?: \([A-Za-z0-9_-]{1,40}\))?")


class Usage(Exception):
    pass


# --- the token and the default route -------------------------------------------------------------------------------------
def token_path(env) -> Path | None:
    if env.get(TOKEN_ENV):
        return Path(env[TOKEN_ENV])
    base = env.get("LOCALAPPDATA")
    return Path(base) / "MissionControl" / hook_forward.TOKEN_FILE if base else None


def _proof(key: bytes, header: str, status: int, body: bytes) -> str:
    """channel.sign_response, restated (stdlib only; test_agents_c3_status checks the two agree)."""
    nonce = header.split(".")[2]
    message = b"\0".join((b"mc-resp-v1", nonce.encode(), str(int(status)).encode(),
                          hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verified(key: bytes, header: str, status: int, body: bytes, proof) -> bool:
    return isinstance(proof, str) and HEX64_RX.fullmatch(proof) is not None \
        and hmac.compare_digest(_proof(key, header, status, body), proof)


def request_body(ids: list[str], listing: bool = False) -> bytes:
    body = {"request_ids": ids} if ids else {}
    if listing:
        body["list"] = True  # wi-l
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def post_status(key: bytes, port: int, ids: list[str], listing: bool = False) -> tuple[str, int | None, dict | None]:
    """(state, status, body): state ok (a verified answer, any status) / unverified / down."""
    raw = request_body(ids, listing)
    header = hook_forward.sign(key, "POST", ROUTE, raw)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
        try:
            conn.request("POST", ROUTE, body=raw, headers={"Content-Type": "application/json", "X-MC-Auth": header,
                                                           "Host": f"127.0.0.1:{port}"})
            answer = conn.getresponse()
            data = answer.read(MAX_ANSWER + 1)
            status, proof = answer.status, answer.getheader(RESPONSE_HEADER)
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return "down", None, None
    if len(data) > MAX_ANSWER or not verified(key, header, status, data, proof):
        return "unverified", status, None
    try:
        body = json.loads(data)
    except ValueError:
        return "unverified", status, None
    return ("ok", status, body) if isinstance(body, dict) else ("unverified", status, None)


# --- reading answers (only checked shapes are ever printed) --------------------------------------------------------------
def _n(value) -> int:
    return value if type(value) is int and 0 <= value <= 10 ** 6 else 0


def clean_counts(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    needs = raw.get("needs_you") if isinstance(raw.get("needs_you"), dict) else {}
    kinds = {k: _n(needs.get(k)) for k in NEED_KINDS}
    # second review M2: the server's total (bounded), never a re-sum here: it is the badge's number
    return {"needs_you": {"total": _n(needs.get("total")), **kinds}, "working": _n(raw.get("working")),
            "stuck": _n(raw.get("stuck")), "waiting": _n(raw.get("waiting")), "idle": _n(raw.get("idle")),
            "your_turn": _n(raw.get("your_turn")),  # wi-n: + waiting, idle, your_turn (the page's own numbers)
            "done": _n(raw.get("done"))}  # 5.3 E2b item 8: the Finished fold (a collector from before it: 0)


def _label(value) -> str | None:
    return value if isinstance(value, str) and LABEL_RX.fullmatch(value) else None


def clean_launch(raw) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("launch"), str) \
            or not re.fullmatch(r"[0-9a-f]{8}", raw["launch"]):
        return None
    findings = raw.get("findings")
    checks = raw.get("checks")
    elapsed = raw.get("elapsed_s")
    return {
        "launch": raw["launch"], "relation": raw.get("relation") if raw.get("relation") in ("requested", "continues",
                                                                                              "by claim") else None,
        "template_id": _label(raw.get("template_id")) or "other",
        "status": raw.get("status") if raw.get("status") in ("starting", "running", "stopping", "ended") else "unknown",
        "outcome": raw.get("outcome") if raw.get("outcome") in OUTCOMES else None,
        "verdict": raw.get("verdict") if raw.get("verdict") in VERDICTS else None,
        "findings": {k: _n(findings.get(k)) for k in ("high", "medium", "low")} if isinstance(findings, dict) else None,
        "fixed": raw.get("fixed") if type(raw.get("fixed")) is int and 0 <= raw["fixed"] <= 999 else None,
        "skipped": raw.get("skipped") if type(raw.get("skipped")) is int and 0 <= raw["skipped"] <= 999 else None,
        "checks": {"passed": _n(checks.get("passed")), "total": _n(checks.get("total"))}
        if isinstance(checks, dict) else None,
        "checks_passed": raw.get("checks_passed") if type(raw.get("checks_passed")) is bool else None,
        "elapsed_s": round(float(elapsed), 1) if type(elapsed) in (int, float) and 0 <= elapsed <= 10 ** 7 else None,
    }


def _ref(value) -> bool:
    return type(value) is int and 0 <= value < MAX_ROWS


def clean_agent(raw, position: int | None = None) -> dict | None:
    """wi-l: one agent row, or None when any field fails (the whole row is dropped, never patched). wi-n: a bad `ref`
    (not an index, or not the row's own `position` in the answer when given) drops the row; a bad `parent` (not an
    index, or the row's own) is null (the row is still right, only not nested)."""
    if isinstance(raw, dict) and "background" not in raw:
        raw = {**raw, "background": None}  # 5.2 BG: a collector from before the field: no background
    if isinstance(raw, dict) and "eta" not in raw:
        raw = {**raw, "eta": None}  # 5.2 ETA: a collector from before the field: no estimate
    if isinstance(raw, dict) and "work_ended_at" not in raw and "work_label" not in raw:
        raw = {**raw, "work_ended_at": None, "work_label": None}  # 5.2 BW: a collector from before the fields
    if isinstance(raw, dict) and "family" not in raw:
        raw = {**raw, "family": None}  # 5.2 FE: a collector from before the field: no family summary
    token = raw.get("token") if isinstance(raw, dict) else None  # 5.2 CM: kept only when it is the pattern in full
    if isinstance(raw, dict) and "token" in raw:
        if not isinstance(token, str) or not TOKEN_RX.fullmatch(token) or token.startswith("-"):
            return None
        raw = {k: v for k, v in raw.items() if k != "token"}
    if not isinstance(raw, dict) or set(raw) != ROW_KEYS or not _ref(raw["ref"]) \
            or (position is not None and raw["ref"] != position):
        return None
    label, kind, status, minutes, reason = (raw[k] for k in ("label", "kind", "status", "minutes", "reason"))
    parent = raw["parent"] if _ref(raw["parent"]) and raw["parent"] != raw["ref"] else None
    if not isinstance(label, str) or not ROW_LABEL_RX.fullmatch(label) or label != label.strip():
        return None
    if kind not in ROW_KINDS or status not in ROW_STATUSES:
        return None
    if type(minutes) is not int or not 0 <= minutes <= MAX_MINUTES:
        return None
    if (reason not in ROW_REASONS) if status == "needs_you" else (reason is not None):
        return None
    background = raw.get("background")  # 5.2 BG: "tests" | "other", else null (5.2 FE: on any row's status); a
    # collector from before the field sends no key, and its rows are kept with no background
    if background is not None and background not in ROW_BACKGROUNDS:
        return None
    eta = raw.get("eta")  # 5.2 ETA: a "tests" row's estimate, else null; a collector from before it sends none
    if eta is not None and (background != "tests" or clean_eta(eta) is None):
        return None
    work_at, work_label = raw["work_ended_at"], raw["work_label"]  # 5.2 BW: when a your_turn row's held-back work
    # ended (a ts) and what it was (a fixed label): both or neither, on a your_turn row only
    if (work_at is None) != (work_label is None):
        return None
    if work_at is not None and (status != "your_turn" or not isinstance(work_at, str) or not TS_RX.fullmatch(work_at)
                                or work_label not in WORK_LABELS):
        return None
    family = raw["family"]  # 5.2 FE: an idle session's helpers, else null (on a needs_you row only for a decision)
    if family is not None and ((status == "needs_you" and reason != "decision") or clean_family(family) is None):
        return None
    out = {"label": label, "kind": kind, "status": status, "minutes": minutes, "reason": reason, "ref": raw["ref"],
           "parent": parent, "background": background, "eta": None if eta is None else clean_eta(eta),
           "work_ended_at": work_at, "work_label": work_label,
           "family": None if family is None else clean_family(family)}
    return out if token is None else {**out, "token": token}


def clean_oldest(raw, rows: list[dict] | None) -> int | None:
    """5.2 CM: the answer's `oldest`: the ref of a kept row, else null."""
    refs = {r["ref"] for r in rows or []}
    return raw if _ref(raw) and raw in refs else None


def clean_capabilities(raw) -> list[str]:
    """5.2 CM: the answer's `capabilities`: the known command words it lists, in order, once each (none: [])."""
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(c for c in raw[:16] if isinstance(c, str) and c in CAPABILITIES))


def clean_family(raw) -> dict | None:
    """5.2 FE: a family summary exactly as the route serves it (status_route.served_family), or None: exactly these
    keys (any order: the channel sorts them), 1 to MAX_FAMILY_RUNS busy helpers, the working ones within it, the open
    test runs at most one more (the session's own), ts strings, a range only beside a due time and its low end not
    after its high end, `over` a bool that is true only with test runs open and no due time."""
    if not isinstance(raw, dict) or set(raw) != set(FAMILY_KEYS):
        return None
    helpers, working, tests, due, spread, over = (raw[k] for k in FAMILY_KEYS)

    def count(v, hi: int) -> bool:
        return type(v) is int and 0 <= v <= hi

    def ts(v) -> bool:
        return isinstance(v, str) and TS_RX.fullmatch(v) is not None

    if not count(helpers, MAX_FAMILY_RUNS) or helpers < 1 or not count(working, helpers) \
            or not count(tests, helpers + 1) or type(over) is not bool:
        return None
    if due is not None and not ts(due):
        return None
    if spread is not None and not (isinstance(spread, list) and len(spread) == 2 and all(ts(v) for v in spread)
                                   and spread[0] <= spread[1] and due is not None):
        return None
    if over and (due is not None or tests == 0):
        return None
    return {"helpers": helpers, "helpers_working": working, "tests_open": tests, "next_due": due,
            "next_range": None if spread is None else list(spread), "over": over}


def _epoch(value: str) -> float:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


def family_words(family: dict | None, now: float) -> str | None:
    """5.2 FE: the family summary in short words at `now` (epoch s), the page's rule (common.tsx familyWords):
    "waiting on 3 helpers, next result in ~8 min (5-20)", "... (up to 20)" once past the soonest low end,
    "waiting on 2 helpers, overdue", "waiting on 1 helper, tests running" (open test runs with no estimate yet), or
    "waiting on 2 helpers" (none open). None without a summary."""
    if family is None:
        return None
    n = family["helpers"]
    head = f"waiting on {n} helper{'' if n == 1 else 's'}"
    if family["over"]:
        return f"{head}, overdue"
    due = family["next_due"]
    if due is None:
        return f"{head}, tests running" if family["tests_open"] > 0 else head
    left = _epoch(due) - now
    spread = family["next_range"]
    if spread is not None and left <= 0:  # past the soonest usual time, inside its range: as the pill's "up to"
        return f"{head}, next result in up to {_eta_minutes(max(0.0, _epoch(spread[1]) - now))} min"
    words = f"{head}, next result in ~{_eta_minutes(max(0.0, left))} min"
    if spread is None:
        return words
    low, high = (max(0.0, _epoch(v) - now) for v in spread)
    a, b = _eta_minutes(low), _eta_minutes(high)
    if low <= 0:
        return f"{words} (up to {b})"
    return words if a == b else f"{words} ({a}-{b})"


def clean_eta(raw) -> dict | None:
    """5.2 ETA: an estimate exactly as the route serves it (status_route.served_eta), or None: exactly these keys (in
    any order), a ts,
    whole seconds within MAX_ETA_S, the range null or [low, high] around the usual time, a run count in its bounds.
    5.2 TL: the scope ("suite" | "focused") and the runs it rests on ([end ts, whole seconds], one per run counted); an
    older collector's estimate without the two keys is kept with both null.
    5.2 LH: the keys are checked as a SET, in any order: the channel serializes every answer with sorted keys
    (channel._reply), so an order check dropped every served estimate's row (the idle "tests running" helpers).
    5.2 TP: + progress (clean_progress); an estimate from before TP (no progress key) is kept with progress null."""
    if isinstance(raw, dict) and set(raw) == set(ETA_OLD_KEYS):
        raw = {**raw, "scope": None, "recent": None}  # 5.2 TL: a collector from before the fields
        old = True
    else:
        old = False
    if isinstance(raw, dict) and set(raw) == set(ETA_TL_KEYS):
        raw = {**raw, "progress": None}  # 5.2 TP: a collector from before the field: no live progress
    if not isinstance(raw, dict) or set(raw) != set(ETA_KEYS):
        return None
    started, usual, spread, runs, scope, recent, progress = (raw[k] for k in ETA_KEYS)

    def whole(v) -> bool:
        return type(v) is int and 0 <= v <= MAX_ETA_S

    if usual is None:  # planner fix (5.2 TP): a history-less estimate, kept only for its live counts
        counts = clean_progress(progress)
        if not isinstance(started, str) or not TS_RX.fullmatch(started) or spread is not None or type(runs) is not int \
                or runs != 0 or scope not in (*ETA_SCOPES, None) or recent != [] or counts is None:
            return None
        return {"started": started, "usual_s": None, "range_s": None, "runs": 0, "scope": scope, "recent": [],
                "progress": counts}

    if not isinstance(started, str) or not TS_RX.fullmatch(started) or not whole(usual) \
            or type(runs) is not int or not ETA_MIN_RUNS <= runs <= ETA_LAST_RUNS:
        return None
    if spread is not None and not (isinstance(spread, list) and len(spread) == 2 and all(whole(v) for v in spread)
                                   and spread[0] <= usual <= spread[1]):
        return None
    if not old and (scope not in ETA_SCOPES or not isinstance(recent, list) or len(recent) != runs or not all(
            isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and TS_RX.fullmatch(r[0]) and whole(r[1])
            for r in recent)):
        return None
    return {"started": started, "usual_s": usual, "range_s": None if spread is None else list(spread), "runs": runs,
            "scope": scope, "recent": None if recent is None else [[r[0], r[1]] for r in recent],
            "progress": clean_progress(progress)}


def clean_progress(raw) -> dict | None:
    """5.2 TP: an estimate's live counts as the route serves them (status_route.served_progress), or None: exactly
    these keys (in any order), whole numbers, total above 0, done and failed at most total. A malformed one is no
    progress; the estimate itself is kept. run_s: whole seconds within MAX_ETA_S; paced: a bool."""
    if not isinstance(raw, dict) or set(raw) != set(PROGRESS_KEYS):
        return None
    done, total, failed, run_s, paced = (raw[k] for k in PROGRESS_KEYS)
    if not all(type(v) is int and 0 <= v <= MAX_TESTS for v in (done, total, failed)) or total == 0 \
            or done > total or failed > total:
        return None
    if type(run_s) is not int or not 0 <= run_s <= MAX_ETA_S or type(paced) is not bool:
        return None
    return {"done": done, "total": total, "failed": failed, "run_s": run_s, "paced": paced}


def _eta_minutes(seconds: float) -> int:
    return max(1, int(seconds / 60 + 0.5))  # (half up, as the page's Math.round)


def eta_progress(eta: dict | None, now: float) -> tuple[float, bool] | None:
    """5.2 TL: (fraction, over) at `now` (epoch s), the page's rule (common.tsx etaProgress): the expected finish is the
    usual time, or the high end of the range; the fraction is elapsed / expected, at most 1; over from the moment the
    elapsed time equals it. None when the start can't be read."""
    if eta is None:
        return None
    try:
        started = datetime.strptime(eta["started"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    elapsed = max(0.0, now - started)
    if eta.get("usual_s") is None:  # planner fix (5.2 TP): no history: the run's own count fills it, never over
        progress = eta.get("progress")
        if not isinstance(progress, dict) or not isinstance(progress.get("total"), int) or progress["total"] <= 0:
            return None
        return min(1.0, progress["done"] / progress["total"]), False
    expected = eta["range_s"][1] if eta["range_s"] is not None else eta["usual_s"]
    if expected <= 0:
        return 1.0, True
    return min(1.0, elapsed / expected), elapsed >= expected


def eta_pace(eta: dict | None) -> float | None:
    """5.2 TP: the seconds left at the run's own rate, run_s x (total - done) / done, when its served progress is paced;
    else None (common.tsx etaPace)."""
    progress = eta.get("progress") if isinstance(eta, dict) else None
    if not isinstance(progress, dict) or progress.get("paced") is not True:
        return None
    done, total, run_s = progress.get("done"), progress.get("total"), progress.get("run_s")
    if not all(type(v) is int for v in (done, total, run_s)) or not 0 < done <= total or run_s < 0:
        return None
    return run_s * (total - done) / done


def eta_words(eta: dict | None, now: float) -> str | None:
    """5.2 TL: the estimate in short words at `now` (epoch s), the page's rule (common.tsx etaShort): "~12 min left",
    then "over by 8 min" from the usual time on; with a range "~10-25 min left", "up to 15 min left" once past its low
    end, then "over by 3 min" past its high end. 5.2 TP: once the run's own counts are paced, its own rate says the
    time left ("about 8 min left", "under 1 min left"; never "over"), as the page's etaPace."""
    found = eta_progress(eta, now)
    if found is None:
        return None
    pace = eta_pace(eta)
    if pace is not None:
        return "under 1 min left" if pace < 30 else f"about {_eta_minutes(pace)} min left"
    if eta["usual_s"] is None:  # planner fix (5.2 TP): no history and not yet paced: no time words at all
        return None
    started = datetime.strptime(eta["started"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
    elapsed = max(0.0, now - started)
    usual, spread = eta["usual_s"], eta["range_s"]
    if found[1]:
        return f"over by {_eta_minutes(elapsed - (spread[1] if spread is not None else usual))} min"
    if spread is None:
        return f"~{_eta_minutes(usual - elapsed)} min left"
    low, high = spread
    if elapsed >= low:
        return f"up to {_eta_minutes(high - elapsed)} min left"
    a, b = _eta_minutes(low - elapsed), _eta_minutes(high - elapsed)
    return f"~{a} min left" if a == b else f"~{a}-{b} min left"


def clean_agents(raw) -> list[dict] | None:
    """The cleaned rows, at most MAX_ROWS, in the collector's order; None when the answer carries no list. wi-n: each
    row's `ref` must be its own position in the answer (else the row is dropped; the kept rows keep their refs); a
    parent naming no kept row is null (a parent may come after its child)."""
    if not isinstance(raw, list):
        return None
    rows = [r for r in (clean_agent(x, i) for i, x in enumerate(raw[:MAX_ROWS])) if r is not None]
    refs = {r["ref"] for r in rows}
    return [{**r, "parent": r["parent"] if r["parent"] in refs else None} for r in rows]


def clean_requests(raw, asked: list[str]) -> list[dict]:
    """One entry per id asked, in order: the collector's answer for it, or unknown."""
    found = {}
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("request_id") in asked and item.get("state") in STATES:
            launches = [c for c in (clean_launch(x) for x in (item.get("launches") or [])[:16]) if c is not None]
            record = item.get("launch_status") if item.get("launch_status") in LAUNCH_RECORD else None
            found[item["request_id"]] = {"request_id": item["request_id"], "state": item["state"],
                                         "launch_status": record, "launches": launches}
    return [found.get(rid, {"request_id": rid, "state": "unknown", "launch_status": None, "launches": []})
            for rid in asked]


# --- the words ------------------------------------------------------------------------------------------------------------
def counts_line(counts: dict) -> str:
    needs = counts["needs_you"]
    parts = [f"{needs[k]} {one if needs[k] == 1 else many}" for k, one, many in KIND_WORDS if needs[k]]
    head = f"needs you: {needs['total']}" + (f" ({', '.join(parts)})" if parts else "")
    return (f"{head} | working: {counts['working']} | waiting: {counts['waiting']} | idle: {counts['idle']}"
            f" | your turn: {counts['your_turn']} | stuck: {counts['stuck']}"
            + (f" | done: {counts['done']}" if counts.get("done") else ""))  # 5.3 E2b item 8: only when there is one


def _elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    return f"{seconds / 3600:.1f} h"


def launch_words(item: dict) -> str:
    words = [item["status"]]
    if item["status"] == "ended":
        if item["outcome"]:
            words.append(item["outcome"])
    elif item["elapsed_s"] is not None:
        words.append(_elapsed(item["elapsed_s"]))
    if item["verdict"]:
        words.append(item["verdict"])
    if item["findings"]:
        f = item["findings"]
        words.append(f"findings {f['high']} high {f['medium']} medium {f['low']} low")
    if item["fixed"] is not None:
        words.append(f"fixed {item['fixed']}, skipped {item['skipped'] or 0}")
    if item["checks"]:
        words.append(f"checks {item['checks']['passed']}/{item['checks']['total']} passed")
    elif item["checks_passed"] is not None:
        words.append("checks passed" if item["checks_passed"] else "checks failed")
    claim = " by claim" if item["relation"] == "by claim" else ""
    return f"{item['template_id']} (launch {item['launch']}{claim}): {', '.join(words)}"


def launches_line(requests: list[dict]) -> str:
    parts = []
    for req in requests:
        if req["launches"]:
            parts.extend(launch_words(x) for x in req["launches"])
        elif req.get("launch_status") == "unlisted":  # second review M1: launched, its launch not listed (yet) anywhere
            parts.append(f"request {req['request_id'][:8]}: launched, launch not listed")
        else:
            parts.append(f"request {req['request_id'][:8]}: {req['state']}")
    return "your launches: " + (" | ".join(parts) if parts else "none")


def child_mark(encoding: str | None = None) -> str:
    """wi-n: CHILD_MARK, or ">" when the output's encoding can't print it (a cp1252 console)."""
    encoding = encoding if encoding is not None else (getattr(sys.stdout, "encoding", None) or "ascii")
    try:
        CHILD_MARK.encode(encoding)
        return CHILD_MARK
    except (LookupError, UnicodeEncodeError):
        return ">"


def agents_table(rows: list[dict] | None, mark: str | None = None, now: float | None = None) -> list[str]:
    """wi-l: a short plain table (ref, label, kind, status, minutes, reason), or one line when there is nothing to show.
    wi-n: a child row's label is indented under the mark and its parent's ref ("↳3 Atlas (Plan)": a subagent of row 3)."""
    if rows is None:
        return ["agents: not listed (the collector did not send a list)"]
    if not rows:
        return ["agents: none"]
    mark = child_mark() if mark is None else mark
    now = time.time() if now is None else now

    def status_cell(r: dict) -> str:  # 5.2 ETA: "idle (tests running, ~12 min left)"
        words = eta_words(r.get("eta"), now)
        background = r.get("background")
        if r["status"] == "idle":
            cell = BACKGROUND_WORDS.get(background, "idle")
        elif background in WORK_WORDS and r["status"] != "working":  # 5.2 FE: "your_turn (tests running, ...)"
            cell = f"{r['status']} ({WORK_WORDS[background]})"
        else:
            cell, words = r["status"], None  # (a working row's background is the page's ring only)
        cell = cell if words is None or not cell.endswith(")") else f"{cell[:-1]}, {words})"
        family = family_words(r.get("family"), now)  # 5.2 FE: "idle; waiting on 3 helpers, next result in ~8 min"
        return cell if family is None else f"{cell}; {family}"

    head = ("#", "label", "kind", "status", "min", "reason")
    cells = [head] + [(str(r["ref"]), r["label"] if r["parent"] is None else f"  {mark}{r['parent']} {r['label']}",
                       r["kind"], status_cell(r), str(r["minutes"]),
                       r["reason"] or "-") for r in rows]
    widths = [max(len(c[i]) for c in cells) for i in range(len(head))]
    return ["  ".join(c[i].rjust(widths[i]) if i in (0, 4) else c[i].ljust(widths[i])
                      for i in range(len(head))).rstrip() for c in cells]


def render(result: dict, as_json: bool) -> str:
    if as_json:
        return json.dumps(result, separators=(",", ":"), sort_keys=True)
    lines = [counts_line(result["counts"]) + (" (partial: the board is still being read)" if result.get("partial")
                                              else "")]  # review R4
    if "agents" in result:  # wi-l: only with --list
        lines.extend(agents_table(result["agents"]))
    if result.get("requests") is not None:
        lines.append(launches_line(result["requests"]))
    return "\n".join(lines)


# --- the default path -----------------------------------------------------------------------------------------------------
def via_ingest(key: bytes, port: int, ids: list[str], send=post_status,
               listing: bool = False) -> tuple[int, dict | str]:
    """(exit code, result) or (exit code, one line to print). wi-l: `listing` asks for the agent list too."""
    state, status, body = send(key, port, ids, True) if listing else send(key, port, ids)
    if state == "down":
        return EXIT_UNVERIFIED, "refused: collector not reachable"
    if state != "ok":
        return EXIT_UNVERIFIED, "refused: the answer was not verified (wrong token, or not the collector)"
    if status != 200 or body.get("ok") is not True:
        error = body.get("error")
        error = error if isinstance(error, str) and error in ERRORS else "refused"
        retry = status == 429 or (status == 503 and error == "busy")  # 5.2 SX: verified above (never a squatter's)
        return (EXIT_RETRY if retry else EXIT_UNVERIFIED), f"refused: {error} (HTTP {int(status)})"
    result = {"via": "ingest", "counts": clean_counts(body.get("counts")), "launcher": body.get("launcher") is True,
              "partial": body.get("partial") is True, "requests": clean_requests(body.get("requests"), ids)
              if ids else None}
    if listing:
        result["agents"] = clean_agents(body.get("agents"))
        if "oldest" in body or "capabilities" in body:  # 5.2 CM (a collector from before CM sends neither)
            result["oldest"] = clean_oldest(body.get("oldest"), result["agents"])
            result["capabilities"] = clean_capabilities(body.get("capabilities"))
    return EXIT_OK, result


# --- --app ----------------------------------------------------------------------------------------------------------------
def app_get(base: str, key: bytes, path: str):
    from tools import agents_soak  # the soak's signed, proof-checked GET (api.sign_api_request / verify_api_response)
    state, body, _ms = agents_soak.api_get(base, key, path, timeout_s=TIMEOUT_S)
    return state, body


def via_app(base: str, key: bytes, session: str | None, level: str, get=app_get) -> tuple[int, dict | str]:
    from core.agents import status_route
    answers = {}
    for name in ("attention", "live", "launches"):
        state, body = get(base, key, f"/api/agents/{name}?privacy={level}")
        if state == "down":
            return EXIT_UNVERIFIED, "--app failed: the dashboard server is not reachable."
        if state == "error":  # review R8: a signed refusal is not the sandbox's stale secret
            return EXIT_UNVERIFIED, APP_ERROR
        if state != "ok":
            return EXIT_UNVERIFIED, APP_STALE
        answers[name] = body
    launches = answers["launches"]
    requests = [r for r in launches.get("requests") or [] if isinstance(r, dict)]
    counts = clean_counts(status_route.app_counts(answers["attention"], answers["live"], len(requests)))
    mine: list[dict] = []
    if session is not None:
        items = [x for x in launches.get("launches") or [] if isinstance(x, dict)]
        # a launch is "yours by claim" when it follows the launch your session is running in (the session's run id),
        # and an open request is yours by claim when it carried your session id
        own_run = schema_run_id(session)
        own = [x.get("launch_id") for x in items if x.get("run_id") == own_run]
        for x in items:
            if x.get("parent_launch") in own or x.get("resumed_from_launch") in own:
                view = status_route.launch_view(x, "by claim")
                if view is not None:
                    mine.append(clean_launch(view))
        for r in requests:
            if r.get("claimed_session") == session and isinstance(r.get("request_id"), str) \
                    and UUID_RX.fullmatch(r["request_id"]):
                mine.append({"request_id": r["request_id"], "state": "open", "launch_status": None, "launches": []})
    claimed = [m for m in mine if "request_id" in m]
    followed = [m for m in mine if "request_id" not in m]
    shaped = claimed + ([{"request_id": None, "state": "launched", "launch_status": "listed", "launches": followed}]
                        if followed else [])
    # wi-m (second review R-M-6): the app still reading its store after a restart says so (`warmup`, `partial`): its
    # counts are then not the whole story, so the line says partial rather than printing them as fact
    partial = any(answers[n].get("partial") is True or answers[n].get("warmup", "ready") != "ready"
                  for n in ("attention", "live"))
    return EXIT_OK, {"via": "app", "counts": counts, "launcher": True, "partial": partial,
                     "requests": shaped if session else None}


def schema_run_id(session: str) -> str:
    from core.agents import schema
    from core.agents import launcher
    return schema.make_run_id(launcher.AGENT_KIND, session)


def load_app_key() -> bytes:
    from core.agents import api
    return api.load_app_key(api.default_secret_dir())


# --- main -----------------------------------------------------------------------------------------------------------------
def parse(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="The board's counts and your launches, in one plain line.",
                                     epilog="Exit codes: 0 ok, 2 bad arguments, 3 unverified or unreachable, "
                                            "4 unknown request id, 5 --wait-for timed out, "
                                            "6 rate limited or busy for now (verified): try again shortly.")
    parser.add_argument("--request", action="append", default=[], help="a request id request_launch.py printed "
                                                                       "(repeatable, at most 8)")
    parser.add_argument("--wait-for", help="a request id: poll every 10 s until the launch it became ends")
    parser.add_argument("--timeout", type=float, help="with --wait-for: give up after this many seconds")
    parser.add_argument("--json", action="store_true", help="print one JSON line")
    parser.add_argument("--list", action="store_true", help="also the board's agents, as a short table")
    parser.add_argument("--port", type=int, default=hook_forward.DEFAULT_PORT, help="the collector's channel port")
    parser.add_argument("--app", action="store_true", help="outside the sandbox: the app's answers (the app secret)")
    parser.add_argument("--api", default=f"http://127.0.0.1:{os.environ.get('DASHBOARD_PORT', '8000')}",
                        help="with --app: the dashboard server")
    parser.add_argument("--privacy", choices=("off", "semi", "full"), default="full",
                        help="with --app: the level to ask at (counts are the same at every level)")

    def error(message):
        raise Usage(message)

    parser.error = error  # type: ignore[method-assign]
    args = parser.parse_args(argv)
    args.request = [r.strip().lower() for r in args.request]
    if args.wait_for is not None:
        args.wait_for = args.wait_for.strip().lower()
    for rid in args.request + ([args.wait_for] if args.wait_for is not None else []):
        if not UUID_RX.fullmatch(rid):
            raise Usage("a request id is the uuid request_launch.py printed")
    if len(set(args.request + ([args.wait_for] if args.wait_for else []))) > MAX_IDS:
        raise Usage(f"at most {MAX_IDS} request ids")
    if (args.wait_for is None) != (args.timeout is None):
        raise Usage("--wait-for and --timeout go together")
    if args.timeout is not None and not 0 < args.timeout <= 7 * 86400:
        raise Usage("--timeout is 1 s to 7 days")
    if args.app and (args.wait_for is not None or args.request):
        raise Usage("--app reads your launches by claim: no --request or --wait-for")
    if args.app and args.list:
        raise Usage("--list reads the collector's own list: not with --app")
    if not 1024 <= args.port <= 65535:
        raise Usage("bad port")
    if args.app and not re.fullmatch(r"http://127\.0\.0\.1:\d{2,5}", args.api.rstrip("/")):
        raise Usage("--api must be http://127.0.0.1:<port>")
    return args


def _ended(result: dict, rid: str) -> bool | None:
    """True when the request's own launch ended; None when it never will (dismissed, expired, closed, unknown); False:
    keep waiting (open, or launched and its launch running, or not listed anywhere yet, or no launcher to ask)."""
    req = next((r for r in result["requests"] or [] if r["request_id"] == rid), None)
    if req is None or req["state"] in ("dismissed", "expired", "closed", "unknown"):
        return None
    if req["state"] == "open":
        return False
    if req.get("launch_status") == "ended":  # second review M1: its end, from the store (the launcher no longer lists it)
        return True
    if req.get("launch_status") != "listed" or result.get("launcher") is not True:
        return False  # second review M1: "unlisted" (pruned past MAX_SERVED, or no launcher) is never "ended"
    own = next((x for x in req["launches"] if x["relation"] == "requested"), None)
    return own is not None and own["status"] == "ended"


def main(argv=None, env=None, *, send=post_status, get=app_get, app_key=load_app_key, clock=time.monotonic,
         sleep=time.sleep, out=None) -> int:
    env = os.environ if env is None else env
    write = out or (lambda line: print(line, flush=True))
    try:
        args = parse(argv)
    except Usage as error:
        write(f"refused: {error}")
        return EXIT_ARGS
    if args.app:
        try:
            key = app_key()
        except Exception:  # noqa: BLE001 - the reason is a check name in the app; here only the fixed sentence
            write(APP_STALE)
            return EXIT_UNVERIFIED
        session = env.get(SESSION_ENV)
        session = session.strip().lower() if isinstance(session, str) and UUID_RX.fullmatch(session.strip().lower()) \
            else None
        code, result = via_app(args.api.rstrip("/"), key, session, args.privacy, get=get)
        write(result if isinstance(result, str) else render(result, args.json))
        return code
    path = token_path(env)
    key = hook_forward.read_token(str(path)) if path is not None else None
    if key is None:
        write("refused: no ingest token (is the collector installed?)")
        return EXIT_UNVERIFIED
    ids = list(dict.fromkeys(args.request + ([args.wait_for] if args.wait_for else [])))
    if args.wait_for is None:
        code, result = via_ingest(key, args.port, ids, send=send, listing=args.list)
        if isinstance(result, str):
            write(result)
            return code
        write(render(result, args.json))
        asked = result["requests"] or []  # second review L3: 4 only when EVERY id asked is unknown
        return EXIT_UNKNOWN if asked and all(r["state"] == "unknown" for r in asked) else EXIT_OK
    deadline = clock() + args.timeout
    last: tuple[int, dict | str] = (EXIT_UNVERIFIED, "refused: collector not reachable")
    pause, limited = POLL_S, 0
    while True:
        code, result = via_ingest(key, args.port, ids, send=send, listing=args.list)
        if isinstance(result, str) and "not verified" in result:
            write(result)  # a squatter on the port, or a wrong token: never keep asking it
            return code
        if not isinstance(result, str):
            last, pause, limited = (code, result), POLL_S, 0
            done = _ended(result, args.wait_for)
            if done is None or done:
                write(render(result, args.json))
                if done is None:
                    state = next(r["state"] for r in result["requests"] if r["request_id"] == args.wait_for)
                    return EXIT_UNKNOWN if state == "unknown" else EXIT_OK
                return EXIT_OK
        else:
            if "(HTTP 4" in result and "(HTTP 429)" not in result:  # review R6: a refusal that waiting won't fix
                write(result)
                return code
            last = (code, result)  # unreachable or rate limited for now: ask again at the next poll
            # second review L2: the status bucket is shared by every token holder: back off while it answers 429
            limited = limited + 1 if "(HTTP 429)" in result else 0  # 10, 20, 40, 60, 60 ... s
            pause = min(MAX_BACKOFF_S, POLL_S * 2 ** min(limited - 1, 8)) if limited else POLL_S
        if clock() + pause > deadline:
            break
        sleep(pause)
    code, result = last
    if isinstance(result, str):
        write(result)
        return code
    write(render(result, args.json))
    write(f"timed out waiting for request {args.wait_for[:8]}")
    return EXIT_TIMEOUT


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
