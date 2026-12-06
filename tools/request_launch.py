"""Stage 4 B8c: ask Mission Control for a launch (docs/briefs/s4-b8c-requests.md; fe1-common.md "How an agent asks for a
launch").

    python tools/request_launch.py --template implementer --repo "C:/path/to/repo" --brief docs/briefs/x.md --slot 4
    python tools/request_launch.py --template second-reviewer --repo "C:/path/to/repo" --after 1a2b3c4d
    python tools/request_launch.py --job soak --repo "C:/path/to/dashboard" --param minutes=60     (stage 5.1 C1a)

A job request (--job) names a saved job (pipeline-templates/jobs/<id>.json) and its typed params as name=value pairs
(whole numbers, true/false, a listed label, a 40-hex commit); the collector validates them against the job like the launch
dialog. A filled-in param (the app's port) is never asked for: it is found when the user opens the request in the app.

The request is signed with the collector's ingest token (the same one the hooks use) and sent to the collector's
/ingest/launch-request. Nothing runs: the request waits on the Agents page under Needs you -> Launch requests until the
user reviews it and approves it with Windows Hello (or dismisses it; it expires after 24 h). The token is read from the
MissionControl folder and never printed; the only output is the request id and its state, or one fixed error word.
Stdlib only (plus the standalone hook forwarder's signer), so any Python can run it."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import hook_forward  # noqa: E402  (stdlib only: the hooks' standalone signer)

ROUTE = "/ingest/launch-request"
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ERROR_RX = re.compile(r"[a-z][a-z ]{0,39}")
REPO_ID_RX = re.compile(r"h:[0-9a-f]{16}")  # a listed launch repo's id (agents_settings.valid_project_hash)
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"  # set in a Claude Code session (verified for B8c: UUID shape); a claim only
TIMEOUT_S = 20.0


def default_mc_dir() -> Path | None:
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "MissionControl" if base else None


PARAM_RX = re.compile(r"([a-z][a-z_]{0,31})=([A-Za-z0-9_.-]{1,40})")  # a job param: a name and a plain value


def param_pair(text: str) -> tuple[str, str]:
    """argparse type for --param: NAME=VALUE with a plain value (the collector checks its type against the job)."""
    m = PARAM_RX.fullmatch(text)
    if m is None:
        raise argparse.ArgumentTypeError("a param is NAME=VALUE (a short lowercase name, a plain value)")
    return m.group(1), m.group(2)


def build_body(args, env=None) -> dict:
    """The request as the collector reads it: only the fields given, the repo as an absolute path, the session a claim."""
    env = os.environ if env is None else env
    # a listed repo id as given; a path made absolute WITHOUT resolve() (second review nit: resolve() follows links and
    # junctions, so the path could stop matching the listed one, which the collector compares with normpath only)
    repo = args.repo if REPO_ID_RX.fullmatch(args.repo) else os.path.abspath(args.repo)
    job = getattr(args, "job", None)
    body = {"job": job, "repo": repo} if job is not None else {"template": args.template, "repo": repo}
    for key, value in (("brief", args.brief), ("slot", args.slot), ("model", args.model),
                       ("parent_launch", args.after)):
        if value is not None:
            body[key] = value
    params = getattr(args, "param", None)
    if params:
        body["params"] = dict(params)
    session = args.session if args.session is not None else env.get(SESSION_ENV)
    if isinstance(session, str) and UUID_RX.fullmatch(session.strip().lower()):
        body["claimed_session"] = session.strip().lower()
    return body


def send(body: dict, key: bytes, port: int) -> tuple[int | None, dict | None]:
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-MC-Auth": hook_forward.sign(key, "POST", ROUTE, raw),
               "Host": f"127.0.0.1:{port}"}
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
        try:
            conn.request("POST", ROUTE, body=raw, headers=headers)
            answer = conn.getresponse()
            text = answer.read(4096)
            status = answer.status
        finally:
            conn.close()
    except OSError:
        return None, None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    return status, parsed if isinstance(parsed, dict) else None


def describe(status: int | None, answer: dict | None) -> tuple[int, str]:
    """(exit code, the one line printed): only checked shapes from the collector, never anything else."""
    if status is None:
        return 2, "refused: collector not reachable"
    if status == 200 and answer and answer.get("ok") is True and isinstance(answer.get("request_id"), str) \
            and UUID_RX.fullmatch(answer["request_id"]) and answer.get("state") == "open":
        return 0, f"request {answer['request_id']} open (waiting for the user's review and Windows Hello)"
    if status == 200 and answer == {"ok": True, "state": "open"}:  # an identical request another session opened
        return 0, "an identical request is already open (waiting for the user's review and Windows Hello)"
    error = answer.get("error") if answer else None
    error = error if isinstance(error, str) and ERROR_RX.fullmatch(error) else "refused"
    return 1, f"refused: {error} (HTTP {int(status)})"


def main(argv=None, env=None) -> int:
    parser = argparse.ArgumentParser(description="Ask Mission Control for a launch (the user approves it with Hello).")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--template", help="a template id from pipeline-templates/")
    which.add_argument("--job", help="a saved job id from pipeline-templates/jobs/ (C1a)")
    parser.add_argument("--param", action="append", type=param_pair, metavar="NAME=VALUE",
                        help="a job's typed param (repeatable); only with --job")
    parser.add_argument("--repo", required=True, help="the launch repo: its path as listed in Settings -> Launch & approvals")
    parser.add_argument("--brief", help="the brief path in the repo (templates that take one)")
    parser.add_argument("--slot", type=int, help="the port slot 1-9 (templates that take one)")
    parser.add_argument("--model", help="one of the template's models (default: its first)")
    parser.add_argument("--after", help="the launch this step follows (a later pipeline step): full or 8-hex short id")
    parser.add_argument("--session", help=f"the session to name as the asker (default: ${SESSION_ENV}); a claim only")
    parser.add_argument("--port", type=int, default=hook_forward.DEFAULT_PORT, help="the collector's channel port")
    parser.add_argument("--mc-dir", help="the MissionControl folder holding the ingest token")
    args = parser.parse_args(argv)
    if args.param and args.job is None:
        print("refused: --param is only for a job")
        return 2
    if args.param and len({name for name, _ in args.param}) != len(args.param):
        print("refused: a param is given twice")
        return 2
    if not 1024 <= args.port <= 65535:
        print("refused: bad port")
        return 2
    folder = Path(args.mc_dir) if args.mc_dir else default_mc_dir()
    key = hook_forward.read_token(str(folder / hook_forward.TOKEN_FILE)) if folder is not None else None
    if key is None:
        print("refused: no ingest token (is the collector installed?)")
        return 2
    code, line = describe(*send(build_body(args, env), key, args.port))
    print(line)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
