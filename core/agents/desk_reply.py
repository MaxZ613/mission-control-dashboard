"""Stage 5.2 RP: the desk's `reply` command (docs/briefs/s5-2-rp-desk-reply.md, "Part A result" and "Decided 2026-12-01").

The desk (mc-desk, by voice) sends one short reply for a session that is in "your turn":

    agents_command.py --command reply --source voice --target oldest-your-turn|REF --expect TOKEN --text-stdin --json

with the text on stdin. NOTHING here ever types into a session. Nothing outside the Claude app can do that safely (part A:
the app's agent messaging speaks as another session, hooks add system notes, a headless resume is a second writer), so:
  1. the desk's command only makes a PENDING reply (memory only, never written to a file), after these checks, all on
     the collector's writer thread against the same status rows the desk read:
       * the target is a MAIN Claude Code session in "your turn" (the user's choice 2a: never a needs-you row, a stuck or
         working one, a run with a parent on either family edge, any session in a loop repo, a launch request, another
         agent kind; a detached side session counts as main: may_reply);
       * `--target oldest-your-turn` resolves only when exactly ONE such session waits (choice 3a: two or more is refused
         `ambiguous`, the desk must name one by its ref); none waiting is refused `changed` (CM's --expect rule);
       * `--expect` (always required) still matches the target's row token (CM's keyed hash over the run, its status and
         its turn end: a new turn end, a prompt typed meanwhile or another state changes it): else refused `changed`;
       * at most ONE pending reply at a time (another is refused `pending`), and reply requests are rate-limited
         (RATE_GAP_S apart, RATE_PER_HOUR an hour) so nothing can flood the user with confirm cards;
       * the app is listening (else refused `app_closed`: nobody would see the card);
       * the text: printable ASCII, 1 to TEXT_MAX characters (mc-desk's valid_reply; a body breaking it is a 400).
  2. the app shows a confirm card with the FULL text and the target (it learns that a reply waits from the desk file's
     marker {"id", "until"}, then asks for the text through the signed settings route: `{"desk_reply": "view", "id"}`).
  3. the user's tap (`{"desk_reply": "open", "id"}`) re-checks the target and its token here, then hands the text back
     once; the app puts it on the clipboard (cleared after about 60 s, only if it still holds the reply) and opens the
     session (the existing claude:// link for a desktop session; a terminal session is not focused: the card says so).
  4. the user pastes it into the session's own box and presses Enter. THAT keypress is the confirm.

**The tap is not a security gate, and is not meant to be one** (the user's decision, 2026-12-01). RP's first check
found that an agent in the Claude app can read the real app secret (through the loopback admin share, outside the app's
overlay), so it could sign the tap itself. That would gain it nothing it can't already do: the tap only copies text and
opens a session, which any agent can do without a key. What protects the user is that the words enter only through the
Claude app's own box, where they sit visible until the user presses Enter. The checks above keep the desk's reply
aimed, fresh and rare; they are not what stops a forged reply. For the same reason (accepted with that decision), an
agent holding the app secret can also READ a pending reply's words through `view`, or open or cancel it before the
user does (the card then never shows, and the user simply says it again).

Known limits: a tap whose answer is lost on the way back (a timeout after the collector ran it) has used the reply up
(it is handed back once only); the user says it again. Expiry runs on the collector's monotonic clock, the card's
countdown on the wall clock's `until`: a wall-clock jump can only make the card vanish early or late, never extend
the collector's 2 minutes. A collector restart loses a waiting reply (it is memory only): the log's last entry for it
stays `waiting`, and the rate history starts again. One waiting reply blocks others, so a desk-key holder can keep the
slot full within the hourly limit (accepted: the user can cancel, and the key can be unpaired).

A pending reply expires after PENDING_TTL_S (about 2 minutes) unconfirmed. `undo` cancels a pending reply (only before
the tap); nothing can take back a reply once the user pressed Enter, and the desk's answer always says `undo: false`.

The log (CM's command log): the source, the target row's status and kind, the reply's LENGTH and a fixed word: `waiting`
(made), `opened` (the tap), `sent` (a user's UserPromptSubmit reached that session within SENT_WINDOW_S after the tap:
matched by run and time only, since the hooks never carry the prompt's words: it means "a prompt the hooks count as
the user's reached that session", which in practice is the paste), `expired`, `cancelled`, or a refusal.
The words never go into the log, the desk file, a URL or any error text; they travel only from the desk to the
collector's memory, and from there to the app on the user's screen.
"""

from __future__ import annotations

import dataclasses
import hmac
import os
import re
from collections import deque
from datetime import datetime, timedelta

from . import desk, quiet, schema

COMMAND = "reply"
OLDEST_YOUR_TURN = "oldest-your-turn"  # mc-desk voice/commands.py REPLY_TARGET
TEXT_MAX = 120  # characters: mc-desk's REPLY_TEXT_MAX (its valid_reply), the desk's own contract
TEXT_RX = re.compile(r"[ -~]+")  # fullmatch: printable ASCII only (fix round: nothing invisible rides behind the words)
PENDING_TTL_S = 120.0  # an unconfirmed reply expires
SENT_WINDOW_S = 300.0  # a user prompt in the session this long after the tap is logged `sent` (short: run and time only)
RATE_GAP_S = 10.0  # reply requests: at most one per 10 s ...
RATE_PER_HOUR = 20  # ... and 20 an hour
REPLY_KIND = "claude"  # only Claude Code sessions (the claude:// link opens a desktop one; a CLI one is pasted by hand)
APP_ACTIONS = ("view", "open", "cancel")
APP_RESULTS = ("waiting", "opened", "cancelled", "changed", "gone")
LABEL_MAX = 120  # the served row label's own cap


# --- the text --------------------------------------------------------------------------------------------------------------
def clean_text(raw) -> str | None:
    """The reply as it may be shown and pasted, or None: mc-desk's valid_reply exactly, printable ASCII (" " to "~") of
    1 to TEXT_MAX characters with no leading or trailing space. A category deny-list was not enough (second review):
    variation selectors, U+034F, Hangul fillers, U+2800 and stacked combining marks all render as nothing, so an agent
    with the desk key could hide words after "yes, go ahead" that neither the card nor the Claude app's box shows, and
    the user's gate is reading before Enter."""
    if not isinstance(raw, str) or not 0 < len(raw) <= TEXT_MAX or raw.strip() != raw:
        return None
    return raw if TEXT_RX.fullmatch(raw) else None


def clean_label(raw) -> str | None:
    """The target's label as the card may show it: the same printable-ASCII rule (an empty label is allowed, shown as
    "a session"); anything else is served as "" rather than shown."""
    if not isinstance(raw, str) or len(raw) > LABEL_MAX:
        return None
    return raw if raw == "" or TEXT_RX.fullmatch(raw) else None


def parse_body(body) -> dict | None:
    """A reply as the route takes it (desk.parse_body hands a `reply` body here), or None: exactly desk.BODY_KEYS plus
    `text`; the target `oldest-your-turn` or a ref; `expect` always, a token; no minutes, no undo_of."""
    if not isinstance(body, dict) or set(body) != desk.BODY_KEYS | {"text"} or body["command"] != COMMAND:
        return None
    cid, source, target, expect = body["id"], body["source"], body["target"], body["expect"]
    if not isinstance(cid, str) or not desk.ID_RX.fullmatch(cid) or source not in desk.SOURCES:
        return None
    if not (target == OLDEST_YOUR_TURN or desk._int(target, range(desk.MAX_REF + 1))):
        return None
    if body["minutes"] is not None or body["undo_of"] is not None:
        return None
    if not isinstance(expect, str) or not desk.TOKEN_RX.fullmatch(expect):
        return None
    text = clean_text(body["text"])
    if text is None:
        return None
    return {"id": cid, "command": COMMAND, "source": source, "target": target, "minutes": None, "undo_of": None,
            "expect": expect, "text": text}


# --- the state (memory only) -----------------------------------------------------------------------------------------------
@dataclasses.dataclass
class Pending:
    id: str
    source: str
    run_id: str  # never served to the desk; the app gets it to find the session's desktop id
    token: str  # the row token the desk checked: the tap re-checks it
    label: str  # the row's served label (a project label, never a title)
    status: str
    kind: str
    text: str
    made: float  # monotonic
    until: str  # wall time, the store's format (the desk file's marker)


@dataclasses.dataclass
class Opened:
    id: str
    source: str
    run_id: str
    at: datetime  # wall time of the tap
    made: float  # monotonic
    length: int
    status: str
    kind: str


class ReplyState:
    """The desk's reply state: one pending reply, the newest opened one (waiting for its `sent`), the request times."""

    def __init__(self):
        self.pending: Pending | None = None
        self.opened: Opened | None = None
        self.times: deque = deque()

    def admit(self, mono: float) -> bool:
        """A reply request may go ahead: RATE_GAP_S since the last one, fewer than RATE_PER_HOUR in the last hour. Every
        request this lets through counts, whatever its result (refused for another reason too), so a flood can't make
        confirm cards; one turned away here doesn't count (so waiting out the gap always works)."""
        while self.times and mono - self.times[0] >= 3600.0:
            self.times.popleft()
        if self.times and (mono - self.times[-1] < RATE_GAP_S or len(self.times) >= RATE_PER_HOUR):
            return False
        self.times.append(mono)
        return True


def state_of(desk_state: desk.DeskState) -> ReplyState:
    found = getattr(desk_state, "reply", None)
    if not isinstance(found, ReplyState):
        found = desk_state.reply = ReplyState()
    return found


def marker(desk_state: desk.DeskState, now: datetime) -> dict | None:
    """The desk file's marker while a reply waits: {"id", "until"} (never the text, the target or the run id)."""
    found = getattr(desk_state, "reply", None)
    pending = found.pending if isinstance(found, ReplyState) else None
    if pending is None or pending.until <= desk.to_ts(now):
        return None
    return {"id": pending.id, "until": pending.until}


def valid_marker(raw, now: datetime) -> dict | None:
    """The marker read back (the app's server), while it lasts, else None."""
    if not isinstance(raw, dict) or set(raw) != {"id", "until"}:
        return None
    cid, until = raw["id"], raw["until"]
    if not isinstance(cid, str) or not desk.ID_RX.fullmatch(cid) or quiet.parse_ts(until) is None:
        return None
    if until <= desk.to_ts(now) or until > desk.to_ts(now + timedelta(seconds=PENDING_TTL_S + 60)):
        return None
    return {"id": cid, "until": until}


# --- eligibility and the target ---------------------------------------------------------------------------------------------
def may_reply(target: desk.Target, loops: frozenset = frozenset()) -> bool:
    """Choice 2a: a MAIN Claude Code session in "your turn" only. Never a run with a parent on EITHER family edge (the
    run's own envelope `meta.parent`, or the desktop index's `parent_run_id`: a subagent, a side session, a loop's
    session), never a session whose project is a loop repo (`loops`: loop_projects, a session the user started there
    too), never a launch request, a needs-you, stuck, working or idle row, or another agent kind. A DETACHED side
    session (the desktop index's lineageDetached: the user cut it loose, so it keeps no parent) counts as a main
    session."""
    return not target.request and target.row.get("status") == "your_turn" and target.row.get("kind") == REPLY_KIND \
        and target.parent is None and (target.project is None or target.project not in loops)


def _is_loop_repo(path) -> bool:
    """A loop repo is a folder with a `loop.json` and an `immutable/` folder (CLAUDE.md). Existence only: neither is
    ever opened or read."""
    try:
        return os.path.isfile(os.path.join(path, "loop.json")) and os.path.isdir(os.path.join(path, "immutable"))
    except (OSError, TypeError, ValueError):
        return False


def loop_projects(host) -> frozenset:
    """The project hashes of the loop repos the launcher knows: its launch repos that are loop repos, and the repo of
    every loop run it holds (each hashed with the collector's own salted hash, as a session there is). Empty without a
    launcher. Paths stay in memory, never stored or logged."""
    from . import projects
    launcher = getattr(host, "launcher", None)
    hash_value = getattr(launcher, "hash_value", None)
    if launcher is None or not callable(hash_value):
        return frozenset()
    paths = []
    try:
        settings = launcher.settings()
        paths += [r.path for r in getattr(settings, "repos", ()) if _is_loop_repo(r.path)]
    except Exception:  # noqa: BLE001 - an unreadable launch settings file names no loop repo
        pass
    try:
        runs = getattr(getattr(launcher, "loops", None), "runs", {}) or {}
        paths += [r.meta.get("repo_path") for r in list(runs.values()) if isinstance(getattr(r, "meta", None), dict)]
    except Exception:  # noqa: BLE001
        pass
    out = set()
    for path in paths:
        try:
            found = projects.project_hash_of(path, hash_value) if isinstance(path, str) else None
        except Exception:  # noqa: BLE001
            found = None
        if found is not None:
            out.add(found)
    return frozenset(out)


def resolve(targets, target, loops: frozenset = frozenset()) -> tuple[desk.Target | None, str, str]:
    """(the session, "", "") or (None, result, reason). `oldest-your-turn`: the one main session in your turn; none is
    refused `changed` (CM's rule for a command with --expect, which a reply always has: the desk read a waiting session,
    so none now means it moved on), two or more `ambiguous` (the desk must name one). A ref: that row, if a reply may go
    to it."""
    if target == OLDEST_YOUR_TURN:
        found = [t for t in targets or [] if may_reply(t, loops)]
        if not found:
            return None, "refused", "changed"
        if len(found) > 1:
            return None, "refused", "ambiguous"
        return found[0], "", ""
    if targets is None or not 0 <= target < len(targets):
        return None, "refused", "not_listed"
    chosen = targets[target]
    return (chosen, "", "") if may_reply(chosen, loops) else (None, "refused", "not_allowed")


def _entry(state: desk.DeskState, at: datetime, cid, source, status, kind, result: str, reason: str,
           length: int | None) -> dict:
    entry = desk.log_entry(at, cid, source, COMMAND, None, None, result, reason, length=length)
    entry["status"] = status if status in desk.ROW_STATUSES else None
    entry["kind"] = kind if kind in desk.ROW_KINDS else None
    return entry


def expire(state: desk.DeskState) -> bool:
    """A pending reply past its time goes (logged `expired`), and an opened one past SENT_WINDOW_S is forgotten. True
    when something changed. Called under the desk lock."""
    reply = state_of(state)
    changed = False
    pending = reply.pending
    if pending is not None and state.mono() - pending.made >= PENDING_TTL_S:
        reply.pending = None
        at = quiet.parse_ts(pending.until) or state.wall()
        state.record(_entry(state, at, pending.id, pending.source, pending.status, pending.kind, "nothing", "expired",
                            len(pending.text)))
        changed = True
    if reply.opened is not None and state.mono() - reply.opened.made >= SENT_WINDOW_S:
        reply.opened = None
    return changed


# --- the desk's command ----------------------------------------------------------------------------------------------------
def request(host, state: desk.DeskState, body: dict, now: datetime) -> tuple[int, dict]:
    """One parsed reply (parse_body's dict), on the writer thread, under the desk lock. Makes a pending reply or
    refuses; never delivers anything. The answer is CM's: {"ok", "id", "result", "undo": false, "reason"}."""
    reply = state_of(state)
    cid, source = body["id"], body["source"]
    expire(state)

    def finish(target, result, reason):
        status = target.row.get("status") if target is not None else None
        kind = target.row.get("kind") if target is not None else None
        state.record(_entry(state, now, cid, source, status, kind, result, reason, len(body["text"])))
        return desk.answer(cid, result, reason, False)

    if not reply.admit(state.mono()):
        state.record(_entry(state, now, cid, source, None, None, "refused", "rate_limited", len(body["text"])))
        return 429, {"error": "rate limited"}
    if reply.pending is not None:
        return finish(None, "refused", "pending")
    if not state.app_listening():  # (as CM's open: a card nobody sees would only hold the slot for 2 minutes)
        return finish(None, "refused", "app_closed")
    targets, _quiet = desk._targets(host, now)
    target, result, reason = resolve(targets, body["target"], loop_projects(host))
    if target is None:
        return finish(None, result, reason)
    if not hmac.compare_digest(body["expect"], target.token):
        return finish(target, "refused", "changed")
    reply.pending = Pending(cid, source, target.key, target.token, clean_label(target.row.get("label") or "") or "",
                            target.row["status"], target.row["kind"], body["text"], state.mono(),
                            desk.to_ts(now + timedelta(seconds=PENDING_TTL_S)))
    # The newest command for `undo` only when a reply is made: a refused or rate-limited one must not take the undo
    # slot from the reply still pending (or from an earlier seen or snooze).
    state.last = desk.UndoRecord(cid, COMMAND, state.mono())
    return finish(target, "done", "waiting")


def undo(state: desk.DeskState, undo_of: str) -> tuple[str, str]:
    """`undo` of the newest command when it is a reply: cancels it while it is still pending (before the tap), else
    nothing (a reply the user may already have pasted can't be taken back)."""
    reply = state_of(state)
    expire(state)
    if reply.pending is not None and reply.pending.id == undo_of:
        pending, reply.pending = reply.pending, None
        state.record(_entry(state, state.wall(), pending.id, pending.source, pending.status, pending.kind, "nothing",
                            "cancelled", len(pending.text)))
        return "done", "cancelled"
    return "nothing", "nothing_to_undo"


# --- the app's side (the signed settings route: the app secret) ---------------------------------------------------------------
def is_app_change(body) -> bool:
    return isinstance(body, dict) and "desk_reply" in body


def normalize_app_change(body) -> dict | None:
    """{"desk_reply": "view" | "open" | "cancel", "id": ID} exactly, else None (server.py checks with this first)."""
    if not isinstance(body, dict) or set(body) != {"desk_reply", "id"} or body["desk_reply"] not in APP_ACTIONS:
        return None
    cid = body["id"]
    if not isinstance(cid, str) or not desk.ID_RX.fullmatch(cid):
        return None
    return {"desk_reply": body["desk_reply"], "id": cid}


def _served(pending: Pending) -> dict:
    return {"id": pending.id, "text": pending.text, "label": pending.label, "run_id": pending.run_id,
            "until": pending.until, "length": len(pending.text)}


def app_command(host, body) -> tuple[int, dict]:
    """The app's view, tap or cancel, on the collector's writer thread (the settings route). Not a security gate (see
    the module docstring): it shows, re-checks and hands back the text once, and logs what happened."""
    change = normalize_app_change(body)
    if change is None:
        return 400, {"error": "invalid request"}
    state = getattr(host, "desk", None)
    if not isinstance(state, desk.DeskState):
        return 503, {"error": "desk unavailable"}
    with state.lock:
        reply = state_of(state)
        changed = expire(state)
        pending = reply.pending if reply.pending is not None and reply.pending.id == change["id"] else None
        action = change["desk_reply"]
        if pending is None:
            if changed:
                state.save()
            return 200, {"ok": True, "result": "gone", "reply": None}
        if action == "view":
            return 200, {"ok": True, "result": "waiting", "reply": _served(pending)}
        reply.pending = None
        now = state.wall()
        if action == "cancel":
            state.record(_entry(state, now, pending.id, pending.source, pending.status, pending.kind, "nothing",
                                "cancelled", len(pending.text)))
            return 200, {"ok": True, "result": "cancelled", "reply": None}
        targets, _quiet = desk._targets(host, now)
        current = next((t for t in targets or [] if t.key == pending.run_id), None)
        if current is None or not may_reply(current, loop_projects(host)) \
                or not hmac.compare_digest(current.token, pending.token):
            status = current.row.get("status") if current is not None else pending.status
            kind = current.row.get("kind") if current is not None else pending.kind
            state.record(_entry(state, now, pending.id, pending.source, status, kind, "refused", "changed",
                                len(pending.text)))
            return 200, {"ok": True, "result": "changed", "reply": None}
        at = quiet.parse_ts(desk.to_ts(now)) or now  # (to the store's millisecond, as the prompt's ts is)
        reply.opened = Opened(pending.id, pending.source, pending.run_id, at, state.mono(), len(pending.text),
                              pending.status, pending.kind)
        state.record(_entry(state, now, pending.id, pending.source, pending.status, pending.kind, "done", "opened",
                            len(pending.text)))
        return 200, {"ok": True, "result": "opened", "reply": _served(pending)}


def served_app_answer(body) -> dict | None:
    """server.py's re-check of the collector's answer to a desk_reply change: exactly these fields, else None."""
    if not isinstance(body, dict) or body.get("ok") is not True or body.get("result") not in APP_RESULTS:
        return None
    raw = body.get("reply")
    if raw is None:
        return {"ok": True, "result": body["result"], "reply": None} if body["result"] not in ("waiting", "opened") \
            else None
    if body["result"] not in ("waiting", "opened") or not isinstance(raw, dict) \
            or set(raw) != {"id", "text", "label", "run_id", "until", "length"}:
        return None
    text, label = clean_text(raw["text"]), clean_label(raw["label"])
    if text is None or not isinstance(raw["id"], str) or not desk.ID_RX.fullmatch(raw["id"]) \
            or not isinstance(raw["run_id"], str) or not schema.UUID_RX.fullmatch(raw["run_id"]) \
            or quiet.parse_ts(raw["until"]) is None or raw["length"] != len(text) \
            or label is None:
        return None
    return {"ok": True, "result": body["result"],
            "reply": {"id": raw["id"], "text": text, "label": label, "run_id": raw["run_id"], "until": raw["until"],
                      "length": len(text)}}


# --- `sent`: the user's own prompt in that session ------------------------------------------------------------------------------
def observe(collector, events) -> None:
    """After each append (the collector's writer): a user's own turn.prompted (pj.USER_PROMPT_SOURCES) on the opened
    reply's session, at or after the tap, logs `sent` once. Matched by run and time only (the hooks carry no words).
    Also expires a pending reply past its time. Never raises."""
    from . import projections as pj
    state = getattr(collector, "desk", None)
    if not isinstance(state, desk.DeskState):
        return
    try:
        with state.lock:
            reply = state_of(state)
            if expire(state):
                state.save()
            opened = reply.opened
            if opened is None:
                return
            for event in events or ():
                if not isinstance(event, dict) or event.get("type") != "turn.prompted" \
                        or event.get("run_id") != opened.run_id:
                    continue
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                when = quiet.parse_ts(event.get("ts"))
                if data.get("source") not in pj.USER_PROMPT_SOURCES or when is None or when < opened.at:
                    continue
                reply.opened = None
                state.record(_entry(state, when, opened.id, opened.source, opened.status, opened.kind, "done", "sent",
                                    opened.length))
                return
    except Exception:  # noqa: BLE001 - storing must never fail for the desk's log
        return
