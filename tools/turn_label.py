"""Stage 5.2 TL: say how this turn ends, as the turn's last action (docs/briefs/s5-2-turn-label.md).

    python tools/turn_label.py needs-you      a real question or approval: the Agents page lists the session under Needs you
    python tools/turn_label.py your-turn      done; look when convenient: Your turn, even while background work runs
    python tools/turn_label.py continuing     it carries on by itself (a background run, a wake-up): no alert
    python tools/turn_label.py done           (5.2 SY) finished, and the result has gone to my planner: Done (the
                                              Agents page's Finished fold); no alert, no sound

One fixed label, nothing else: no text of any kind is sent or stored. The label is for the turn that ends right after
it; the session's next turn (a prompt, a wake-up, a task's notice) clears it. Run it in the main session only, never in
a subagent: the session id is the session's, so a subagent's label would name its parent. The collector applies a label
only to a turn end within 5 min of it with no tool call between (the label's own command starts before it), so a stray
or mid-turn label (a subagent's, while its parent still works) is dropped by the parent's next tool call.

How it travels: the same way the Claude Code hooks report. The session id is $CLAUDE_CODE_SESSION_ID (the id the hooks
get as session_id: Claude Code sets it in every command's environment; B8c's request_launch.py reads it the same way).
The body {"hook_event_name": "TurnLabel", "session_id", "label"} is signed with the collector's ingest token (read from
MC_INGEST_TOKEN_FILE or %LOCALAPPDATA%\\MissionControl\\ingest-token by the code only, never printed or logged) and posted
to the collector's /ingest/claude on 127.0.0.1; the answer's proof is checked. The collector stores it as a claim, read
only while the session is live (as every hook event).

Output: one fixed line. Exit codes: 0 sent (the collector took it for checking: it is shown only when it is valid, the
session is live and under its per-minute cap, and a turn end follows), 2 bad arguments (an unknown label, no session id, no token, a bad port),
3 the collector is not reachable or its answer could not be verified. (5.2 SF3) A busy moment is not "not reachable": when
the connection is refused or dropped without an answer (the channel's connection cap closes it at once), or the collector
answers a verified 503 (busy, shutting down), the label is sent again after 0.5 s and then after 1 s (RETRY_WAITS_S)
before "not recorded" is printed. Sending it twice is harmless: the label is one fixed value for this turn end, and the
newest label wins. A try that timed out (TIMEOUT_S) is not repeated, so a stuck collector never holds the turn's end for
three timeouts; nor is an unverified answer or any other refusal (a 429 cap, a 401): waiting 1.5 s fixes neither. Stdlib only (plus the standalone hook forwarder's
signer and the status tool's proof check), so any Python can run it.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import hook_forward  # noqa: E402  (stdlib only: the hooks' standalone signer)
from tools import agents_status  # noqa: E402  (stdlib only on this path: the token's place and the proof check)

ROUTE = "/ingest/claude"  # hook_ingest.ROUTE (a test checks they match)
EVENT = "TurnLabel"  # hook_ingest.LABEL_EVENT
LABELS = {"needs-you": "needs_you", "your-turn": "your_turn", "continuing": "continuing",  # -> schema.TURN_LABEL
          "done": "done"}  # 5.2 SY
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIMEOUT_S = 5.0
MAX_ANSWER = 4096
EXIT_OK, EXIT_ARGS, EXIT_UNVERIFIED = 0, 2, 3
RETRY_WAITS_S = (0.5, 1.0)  # 5.2 SF3: the waits before the second and the third try
RETRY_STATUSES = frozenset({503})  # a verified "busy" / "shutting down" (hook_ingest's own words)


def body_of(label: str, session: str) -> bytes:
    """The request body: the event name, the session id and the fixed label, nothing else."""
    return json.dumps({"hook_event_name": EVENT, "session_id": session, "label": LABELS[label]},
                      separators=(",", ":")).encode("utf-8")


def post(key: bytes, port: int, raw: bytes) -> tuple[str, int | None]:
    """(state, status): ok (a verified answer, any status) / unverified / down (refused, dropped) / slow (5.2 SF3: no
    answer within TIMEOUT_S). Never raises."""
    header = hook_forward.sign(key, "POST", ROUTE, raw)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
        try:
            conn.request("POST", ROUTE, body=raw, headers={"Content-Type": "application/json", "X-MC-Auth": header,
                                                           "Host": f"127.0.0.1:{port}"})
            answer = conn.getresponse()
            data = answer.read(MAX_ANSWER + 1)
            status, proof = answer.status, answer.getheader(agents_status.RESPONSE_HEADER)
        finally:
            conn.close()
    except TimeoutError:  # (socket.timeout; an OSError, so caught first)
        return "slow", None
    except (OSError, http.client.HTTPException):
        return "down", None
    if len(data) > MAX_ANSWER or not agents_status.verified(key, header, status, data, proof):
        return "unverified", status
    return "ok", status


def retryable(state: str, status: int | None) -> bool:
    """5.2 SF3: a try worth repeating: refused or dropped without an answer, or the collector's own verified busy
    answer. Not a timeout ("slow"): one wait of TIMEOUT_S at a turn's end is enough."""
    return state == "down" or (state == "ok" and status in RETRY_STATUSES)


def send_with_retry(send, key: bytes, port: int, raw: bytes, sleep=time.sleep) -> tuple[str, int | None]:
    """Send, and while the result is retryable send again after each of RETRY_WAITS_S; the last result counts."""
    result = send(key, port, raw)
    for wait in RETRY_WAITS_S:
        if not retryable(*result):
            break
        sleep(wait)
        result = send(key, port, raw)
    return result


def describe(state: str, status: int | None) -> tuple[int, str]:
    """(exit code, the one line printed): fixed words and a status number only."""
    if state == "down":
        return EXIT_UNVERIFIED, "not recorded: the collector is not reachable"
    if state == "slow":
        return EXIT_UNVERIFIED, "not recorded: the collector did not answer in time"
    if state == "unverified":
        return EXIT_UNVERIFIED, "not recorded: the answer could not be verified"
    if status == 200:
        return EXIT_OK, "label sent"  # (TL review 4: accepted for checking, not yet shown)
    return EXIT_UNVERIFIED, f"not recorded: refused (HTTP {int(status or 0)})"


def main(argv=None, env=None, send=post, sleep=time.sleep) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Say how this turn ends (one fixed label; run it last).")
    parser.add_argument("label", choices=sorted(LABELS), help="needs-you, your-turn, continuing or done")
    parser.add_argument("--port", type=int, default=hook_forward.DEFAULT_PORT, help="the collector's channel port")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return EXIT_ARGS
    if not 1024 <= args.port <= 65535:
        print("not recorded: bad port")
        return EXIT_ARGS
    session = env.get(SESSION_ENV)
    session = session.strip().lower() if isinstance(session, str) else ""
    if not UUID_RX.fullmatch(session):
        print("not recorded: no session id (run it from a Claude Code session)")
        return EXIT_ARGS
    path = agents_status.token_path(env)
    key = hook_forward.read_token(str(path)) if path is not None else None
    if key is None:
        print("not recorded: no ingest token (is the collector installed?)")
        return EXIT_ARGS
    code, line = describe(*send_with_retry(send, key, args.port, body_of(args.label, session), sleep))
    print(line)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
