"""Stage 5.2 CM: the desk's command tool (docs/briefs/s5-2-cm-desk-command-tool.md; the rules: core/agents/desk.py).

    python tools/agents_command.py --command seen|snooze|focus|open|undo --source voice|gesture --target oldest|REF
                                   [--minutes N] [--undo-of ID] [--expect TOKEN] --json

One signed POST /desk/command to the collector with the DESK KEY (made when the desk is paired in Settings -> Desk; read
from MC_DESK_KEY_FILE or %LOCALAPPDATA%\\MissionControl\\desk-key, never printed), the answer's proof checked. It can only
mark a finished session seen, snooze a row, turn focus on or off, bring a row up in the app, or undo the newest of these
for 2 minutes: never approve, answer, start, stop or change settings.

Strict arguments (any breach is a usage error, exit 64, never 2): no unknown, repeated or abbreviated flag; minutes only
in the command's own set (snooze 15|60, required; focus 0|30|60, or none: on until turned off; none for the rest);
--undo-of only (and always) with undo; --expect only with seen, snooze or open; REF a row's index 0-29; TOKEN
[A-Za-z0-9_-]{1,40}; ID [A-Za-z0-9][A-Za-z0-9._:-]{0,63} (fullmatch); --target always (focus and undo ignore it).

Output: one JSON line, {"ok": bool, "id": str, "result": "done"|"nothing"|"refused", "undo": bool}, plus (5.2 RP, at
mc-desk's request) "reason": the collector's fixed reason word (e.g. "not_allowed", "changed", "nothing_waiting"),
present only when the verified answer carried one of the known words (never on a usage error, a missing key, an
unverified or rate-limited answer; an unknown word is dropped, never echoed). `id` is
this command's id (the tool makes it, the collector logs it; undo takes it back with --undo-of); `undo` says whether this
command can still be undone. Without --json the same in a few words. Never a label, a run id, a path or a token.
Exit codes: 0 done or nothing, 2 refused (not allowed, the target is not on the list, or --expect no longer matches it),
3 the collector not reachable or its answer not verified, 4 no desk key (not paired), 5 rate limited (a verified 429),
64 usage. Only a verified answer is ever 2 or 5: a forged "rate limited" from a squatter on the port is 3.
stdlib only (and the project's stdlib-only signer core/agents/hook_forward.py), like agents_status.py.

5.2 RP, the reply (core/agents/desk_reply.py has the rules):

    python tools/agents_command.py --command reply --source voice --target oldest-your-turn|oldest|REF --expect TOKEN
                                   --text-stdin --json            (the text on stdin, UTF-8, one trailing newline ok)

The text is read from stdin only (never an argument, so it never shows in a process list), printable ASCII
only (" " to "~", no leading or trailing space), 1 to 120 characters: mc-desk's own valid_reply, so nothing invisible
can ride behind what the card and the Claude app's box show; it is sent once to the collector and never printed or logged. `--expect` and
`--text-stdin` are required with reply and refused with anything else; `oldest-your-turn` (mc-desk's word) and
`oldest` mean the one main session in "your turn" (two or more: refused, exit 2; the desk must name a REF). "done"
means a reply is now WAITING for the user's confirm in the app; it is never typed into the session by this tool or
the collector. Its line always says `undo: false` (an undo only cancels it while it waits). Exit codes as above: a
text that breaks the rules is 64, another reply still waiting or two sessions waiting is 2, too many replies is 5.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import hook_forward  # noqa: E402  (stdlib only: the hooks' standalone signer)

ROUTE = "/desk/command"
KEY_ENV = "MC_DESK_KEY_FILE"
KEY_FILE = "desk-key"  # core.agents.desk.KEY_FILE (a test checks they match)
PORT_ENV = "MC_COLLECTOR_PORT"  # as server.py's agents config reads it
RESPONSE_HEADER = "X-MC-Auth-Response"
TIMEOUT_S = 8.0  # the desk's bridge gives the whole tool 10 s
MAX_ANSWER = 4096
HEX64_RX = re.compile(r"[0-9a-f]{64}")
# the contract (core.agents.desk's constants; mc-desk voice/commands.py's: tests check they match)
COMMANDS = ("seen", "snooze", "focus", "open", "undo", "reply")  # 5.2 RP: + reply
SOURCES = ("voice", "gesture")
SNOOZE_MINUTES = (15, 60)
FOCUS_MINUTES = (0, 30, 60)
ROW_COMMANDS = ("seen", "snooze", "open")
ID_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
TOKEN_RX = re.compile(r"[A-Za-z0-9_-]{1,40}")
REF_RX = re.compile(r"0|[1-9][0-9]?")
MAX_REF = 29
MINUTES_RX = re.compile(r"0|[1-9][0-9]?")
FLAGS = ("--command", "--source", "--target", "--minutes", "--undo-of", "--expect", "--json", "--text-stdin")
RESULTS = ("done", "nothing", "refused")
# core.agents.desk.REASONS (a test checks they match): the only words the line's `reason` may carry
REASONS = ("done", "no_change", "nothing_waiting", "not_listed", "changed", "not_allowed", "gone", "app_closed",
           "moved", "nothing_to_undo", "too_late", "not_newest", "undo_of_undo", "rate_limited", "bad_request",
           "repeat_id", "not_saved", "timed_out", "waiting", "opened", "sent", "expired", "cancelled", "ambiguous",
           "pending")
# 5.2 RP: the reply (core.agents.desk_reply's constants: a test checks they match)
REPLY = "reply"
OLDEST_YOUR_TURN = "oldest-your-turn"
TEXT_MAX = 120
TEXT_RX = re.compile(r"[ -~]+")  # fullmatch: printable ASCII only (mc-desk's valid_reply)
EXIT_OK, EXIT_REFUSED, EXIT_UNVERIFIED, EXIT_UNPAIRED, EXIT_RATE, EXIT_USAGE = 0, 2, 3, 4, 5, 64


class Usage(Exception):
    pass


def new_id() -> str:
    """This command's id: "d" and 16 hex (it starts with a letter, so it is never read as a flag after --undo-of)."""
    return "d" + secrets.token_hex(8)


def parse(argv) -> argparse.Namespace:
    """The arguments, strictly (see the module docstring), or Usage."""
    argv = list(argv)
    names = [a.split("=", 1)[0] for a in argv if a.startswith("--")]
    if len(names) != len(set(names)):
        raise Usage("a flag is given twice")
    parser = argparse.ArgumentParser(description="One safe desk command.", allow_abbrev=False, add_help=False)
    parser.add_argument("--command", required=True, choices=COMMANDS)
    parser.add_argument("--source", required=True, choices=SOURCES)
    parser.add_argument("--target", required=True)
    parser.add_argument("--minutes")
    parser.add_argument("--undo-of", dest="undo_of")
    parser.add_argument("--expect")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--text-stdin", dest="text_stdin", action="store_true")

    def error(message):
        raise Usage("bad arguments")

    parser.error = error  # type: ignore[method-assign]
    args = parser.parse_args(argv)
    if (args.command == REPLY) != args.text_stdin:
        raise Usage("--text-stdin goes with reply, and only with reply")
    if args.command == REPLY and args.expect is None:
        raise Usage("reply takes --expect, always")
    if args.command == REPLY and args.target in ("oldest", OLDEST_YOUR_TURN):
        args.target_value = OLDEST_YOUR_TURN
    elif args.target == OLDEST_YOUR_TURN:
        raise Usage("oldest-your-turn is for reply")
    elif args.target == "oldest":
        args.target_value = "oldest"
    elif REF_RX.fullmatch(args.target) and int(args.target) <= MAX_REF:
        args.target_value = int(args.target)
    else:
        raise Usage("--target is oldest or a row's index")
    minutes = None
    if args.minutes is not None:
        if not MINUTES_RX.fullmatch(args.minutes):
            raise Usage("--minutes is a whole number")
        minutes = int(args.minutes)
    if args.command == "snooze" and minutes not in SNOOZE_MINUTES:
        raise Usage("snooze takes --minutes 15 or 60")
    if args.command == "focus" and minutes is not None and minutes not in FOCUS_MINUTES:
        raise Usage("focus takes --minutes 0, 30 or 60, or none")
    if args.command not in ("snooze", "focus") and minutes is not None:
        raise Usage("only snooze and focus take --minutes")
    args.minutes_value = minutes
    if (args.command == "undo") != (args.undo_of is not None):
        raise Usage("--undo-of goes with undo, and only with undo")
    if args.undo_of is not None and not ID_RX.fullmatch(args.undo_of):
        raise Usage("--undo-of is a command id")
    if args.expect is not None and (args.command not in (*ROW_COMMANDS, REPLY) or not TOKEN_RX.fullmatch(args.expect)):
        raise Usage("--expect is a row token, with seen, snooze, open or reply")
    return args


def clean_text(raw) -> str | None:
    """desk_reply.clean_text, restated (stdlib only; a test checks the two agree)."""
    if not isinstance(raw, str) or not 0 < len(raw) <= TEXT_MAX or raw.strip() != raw:
        return None
    return raw if TEXT_RX.fullmatch(raw) else None


def read_text(stream) -> str | None:
    """The reply from stdin: UTF-8 (strict), then the text rule (printable ASCII, at most TEXT_MAX characters) after one
    leading byte-order mark (some shells' pipes add one) and one trailing newline (LF or CRLF) are dropped, else None.
    Read with a cap (the longest reply, a mark and a CRLF), so a flood on stdin is never held."""
    try:
        data = stream.read(TEXT_MAX + 5)
        if stream.read(1):
            return None  # more than any reply can be
        text = data.decode("utf-8") if isinstance(data, bytes) else None
    except (OSError, ValueError, AttributeError):
        return None
    if text is None:
        return None
    text = text[1:] if text.startswith("\ufeff") else text
    text = text[:-2] if text.endswith("\r\n") else text[:-1] if text.endswith("\n") else text
    return clean_text(text)


# --- the key and the request -------------------------------------------------------------------------------------------------
def key_path(env) -> Path | None:
    if env.get(KEY_ENV):
        return Path(env[KEY_ENV])
    base = env.get("LOCALAPPDATA")
    return Path(base) / "MissionControl" / KEY_FILE if base else None


def port_of(env) -> int:
    raw = env.get(PORT_ENV, "")
    return int(raw) if raw.isascii() and raw.isdigit() and 1024 <= int(raw) <= 65535 else hook_forward.DEFAULT_PORT


def request_body(cid: str, args: argparse.Namespace, text: str | None = None) -> bytes:
    body = {"id": cid, "command": args.command, "source": args.source, "target": args.target_value,
            "minutes": args.minutes_value, "undo_of": args.undo_of, "expect": args.expect}
    if args.command == REPLY:
        body["text"] = text  # 5.2 RP: only in the signed body (JSON-escaped ASCII), never an argument or a print
    return json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _proof(key: bytes, header: str, status: int, body: bytes) -> str:
    """channel.sign_response, restated (stdlib only; a test checks the two agree)."""
    nonce = header.split(".")[2]
    message = b"\0".join((b"mc-resp-v1", nonce.encode(), str(int(status)).encode(),
                          hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verified(key: bytes, header: str, status: int, body: bytes, proof) -> bool:
    return isinstance(proof, str) and HEX64_RX.fullmatch(proof) is not None \
        and hmac.compare_digest(_proof(key, header, status, body), proof)


def post(key: bytes, port: int, raw: bytes) -> tuple[str, int | None, dict | None]:
    """(state, status, body): "ok" (a verified answer, any status), "unverified" or "down"."""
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


# --- the answer --------------------------------------------------------------------------------------------------------------
def line(cid: str, ok: bool, result: str, undo: bool, reason=None) -> dict:
    """The stdout line. 5.2 RP (mc-desk's request): + `reason`, a fifth field, only when the verified answer carried
    one of the collector's fixed reason words (REASONS); anything else is left out, never echoed."""
    out = {"ok": bool(ok), "id": cid, "result": result if result in RESULTS else "refused", "undo": bool(undo)}
    if isinstance(reason, str) and reason in REASONS:
        out["reason"] = reason
    return out


def outcome(cid: str, state: str, status: int | None, body: dict | None) -> tuple[int, dict]:
    """(exit code, the line) from the collector's answer. Only a verified answer is ever 0, 2, 5 or (a 400: the body
    the route refused is a bug of ours) 64."""
    refused = line(cid, False, "refused", False)
    if state != "ok" or body is None:
        return EXIT_UNVERIFIED, refused
    if status == 429:
        return EXIT_RATE, refused
    if status == 400:
        return EXIT_USAGE, refused
    if status != 200:
        return EXIT_UNVERIFIED, refused  # busy, shutting down, not saved: not done, try the app
    result, undo, ok = body.get("result"), body.get("undo"), body.get("ok")
    if body.get("id") != cid or result not in RESULTS or type(undo) is not bool or type(ok) is not bool \
            or ok != (result != "refused"):
        return EXIT_UNVERIFIED, refused
    reason = body.get("reason")
    if result == "refused":
        return EXIT_REFUSED, line(cid, False, "refused", False, reason)
    return EXIT_OK, line(cid, True, result, undo and result == "done", reason)


def render(found: dict, as_json: bool) -> str:
    if as_json:
        return json.dumps(found, separators=(",", ":"))
    return f"{found['result']} ({found['id']}{', can be undone' if found['undo'] else ''})"


def main(argv=None, env=None, *, send=post, out=None, make_id=new_id, stdin=None) -> int:
    env = os.environ if env is None else env
    write = out or (lambda text: print(text, flush=True))
    argv = sys.argv[1:] if argv is None else argv
    cid = make_id()
    try:
        args = parse(argv)
    except Usage:
        write(render(line(cid, False, "refused", False), True))
        return EXIT_USAGE
    text = None
    if args.command == REPLY:  # 5.2 RP: the text from stdin, checked before anything is sent (64 when it breaks a rule)
        text = read_text(stdin if stdin is not None else sys.stdin.buffer)
        if text is None:
            write(render(line(cid, False, "refused", False), args.json))
            return EXIT_USAGE
    path = key_path(env)
    key = hook_forward.read_token(str(path)) if path is not None else None
    if key is None:
        write(render(line(cid, False, "refused", False), args.json))
        return EXIT_UNPAIRED
    state, status, body = send(key, port_of(env), request_body(cid, args, text))
    code, found = outcome(cid, state, status, body)
    if args.command == REPLY:  # a reply can't be undone by the desk (an undo only cancels it while it waits)
        found = {**found, "undo": False}
    write(render(found, args.json))
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
