"""Stage 4 B8b: report a script's runs and scores to Mission Control (docs/briefs/s4-b8b-scores.md L6).

Stdlib only and standalone (no import from this repository), so an eval loop in any repo can copy or import it:

    from mc_report import Reporter
    rep = Reporter.from_env()                         # the token path from MC_INGEST_TOKEN_FILE, or LOCALAPPDATA
    loop = rep.run("calendar-eval")                   # -> a Run (the collector made its id and its key)
    it = rep.run("iteration 1", parent=loop)          # an iteration of the loop (only the parent's creator can add one)
    it.score("calendar-v1", {"accuracy": 0.91, "n": 120}, primary="accuracy", direction="higher", split="dev")
    it.end("success"); loop.end("success")

Or from a shell: python tools/mc_report.py run NAME | score RUN KEY DATASET METRICS_JSON | end RUN KEY OUTCOME.

Requests are signed with the collector's ingest token (X-MC-Auth, the same scheme as the hooks) and sent to
POST /ingest/report on 127.0.0.1. The token is read from a file path (an argument, MC_INGEST_TOKEN_FILE, or
%LOCALAPPDATA%\\MissionControl\\ingest-token) and never printed. What a score may hold: metric and check names
[a-z0-9_]{1,40} (at most 32 each), finite numbers, an item key as the sha256 hex of the item (the collector salts it), a
slice and a dataset id as short labels. Scores sent here are labelled "client": the client's own claim.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass

ROUTE = "/ingest/report"
DEFAULT_PORT = 8766
TOKEN_ENV = "MC_INGEST_TOKEN_FILE"
PORT_ENV = "MC_COLLECTOR_PORT"
TIMEOUT_S = 10.0
HEX64 = re.compile(r"[0-9a-f]{64}")
ERROR_RX = re.compile(r"[a-z][a-z ]{0,39}")
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ReportError(Exception):
    """A refused or failed report: one fixed word from the collector (never a value), or "unreachable"."""


def sign(key: bytes, method: str, path: str, body: bytes, *, now_ms: int | None = None, nonce: str | None = None) -> str:
    """The X-MC-Auth value (the channel's v1 request signature)."""
    ts = str(int(time.time() * 1000) if now_ms is None else now_ms).zfill(13)
    nonce = nonce or secrets.token_hex(16)
    message = b"\0".join((b"mc-req-v1", ts.encode(), nonce.encode(), method.upper().encode(), path.encode("utf-8"),
                          hashlib.sha256(body).hexdigest().encode()))
    return f"v1.{ts}.{nonce}.{hmac.new(key, message, hashlib.sha256).hexdigest()}"


def read_token(path: str) -> bytes | None:
    """The ingest token (64 hex, one optional trailing newline) from `path`; None when it is missing or malformed."""
    try:
        with open(path, "rb") as handle:
            text = handle.read(130).decode("ascii", "replace")
    except OSError:
        return None
    text = text.removesuffix("\n").removesuffix("\r")
    return bytes.fromhex(text) if HEX64.fullmatch(text) else None


def token_path(env=None) -> str | None:
    env = os.environ if env is None else env
    if env.get(TOKEN_ENV):
        return env[TOKEN_ENV]
    base = env.get("LOCALAPPDATA")
    return os.path.join(base, "MissionControl", "ingest-token") if base else None


@dataclass(frozen=True)
class Run:
    reporter: "Reporter"
    run: str
    run_key: str

    def score(self, dataset_id: str, metrics: dict, **fields) -> None:
        self.reporter.post({"op": "report_score", "run": self.run, "run_key": self.run_key, "dataset_id": dataset_id,
                            "metrics": metrics, **{k: v for k, v in fields.items() if v is not None}})

    def end(self, outcome: str = "success") -> None:
        self.reporter.post({"op": "report_end", "run": self.run, "run_key": self.run_key, "outcome": outcome})


class Reporter:
    def __init__(self, key: bytes, port: int = DEFAULT_PORT, *, send=None):
        self.key, self.port = key, port
        self._send = send or self._http

    @classmethod
    def from_env(cls, path: str | None = None, env=None) -> "Reporter":
        env = os.environ if env is None else env
        found = path or token_path(env)
        key = read_token(found) if found else None
        if key is None:
            raise ReportError("no ingest token")
        port = int(env.get(PORT_ENV) or DEFAULT_PORT)
        return cls(key, port)

    def _http(self, raw: bytes, auth: str) -> tuple[int | None, bytes]:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT_S)
            try:
                conn.request("POST", ROUTE, body=raw, headers={"Content-Type": "application/json", "X-MC-Auth": auth,
                                                               "Host": f"127.0.0.1:{self.port}"})
                answer = conn.getresponse()
                return answer.status, answer.read(4096)
            finally:
                conn.close()
        except OSError:
            return None, b""

    def post(self, body: dict) -> dict:
        raw = json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        status, text = self._send(raw, sign(self.key, "POST", ROUTE, raw))
        if status is None:
            raise ReportError("unreachable")
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if status == 200 and isinstance(answer, dict) and answer.get("ok") is True:
            return answer
        error = answer.get("error") if isinstance(answer, dict) else None
        raise ReportError(error if isinstance(error, str) and ERROR_RX.fullmatch(error) else "refused")

    def run(self, name: str, *, parent: Run | None = None, harness: dict | None = None) -> Run:
        body: dict = {"op": "report_run", "name": name}
        if parent is not None:
            body.update(parent=parent.run, parent_key=parent.run_key)
        if harness is not None:
            body["harness"] = harness
        answer = self.post(body)
        run, key = answer.get("run"), answer.get("run_key")
        if not isinstance(run, str) or not UUID_RX.fullmatch(run) or not isinstance(key, str) or not HEX64.fullmatch(key):
            raise ReportError("refused")
        return Run(self, run, key)


def item_key(item: str | bytes) -> str:
    """The sha256 hex of an item (what a score's item_key holds; the collector salts it again)."""
    return hashlib.sha256(item if isinstance(item, bytes) else item.encode("utf-8")).hexdigest()


def main(argv=None, env=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        rep = Reporter.from_env(env=env)
        if len(argv) == 2 and argv[0] == "run":
            made = rep.run(argv[1])
            print(f"run {made.run} {made.run_key}")  # the run key is the caller's to keep (it is not the token)
        elif len(argv) == 5 and argv[0] == "score":
            Run(rep, argv[1], argv[2]).score(argv[3], json.loads(argv[4]))
            print("ok")
        elif len(argv) == 4 and argv[0] == "end":
            Run(rep, argv[1], argv[2]).end(argv[3])
            print("ok")
        else:
            print("usage: mc_report.py run NAME | score RUN KEY DATASET METRICS_JSON | end RUN KEY OUTCOME")
            return 2
    except (ReportError, ValueError) as error:
        word = str(error) if isinstance(error, ReportError) else "bad input"
        print(f"refused: {word}")
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
