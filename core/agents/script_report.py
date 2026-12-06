"""Stage 4 B8b: scores from scripts, on the collector's ingest channel (POST /ingest/report).

docs/briefs/s4-b8b-scores.md, Draft 2 H5. A script (an eval loop, a scheduler's scoring run: tools/mc_report.py is the
stdlib client) reports with the ingest token. Three shapes, each one fixed-error, never echoing its input:

  report_run    {op, name, parent?, parent_key?, harness?} -> {ok, run, run_key}
                The COLLECTOR makes the run's uuid and a run key (32 random bytes, hex); it keeps only an HMAC of the key
                under a per-process secret. A child (an iteration of a loop) names its parent run and that run's key, so
                only the client that created the parent can add iterations; a loop has at most MAX_ITERATIONS.
  report_score  {op, run, run_key, dataset_id, metrics, ...}: one eval.score, source "client" (the client's own claim)
  report_end    {op, run, run_key, outcome}: the run ends; nothing more is accepted for it

What the token can and cannot do here (recorded in the report): ANY holder of the ingest token can create script runs and
score them. It can never write a "dashboard" score (the source is set here, a client's `source` is refused), never a score
for the stage-end checks' dataset, never a score for a run it did not create (the run key), never harness.accepted or
.rejected, never a launch or review event, and never a run under a parent that is not an ingest script run of its own.
Bounded (b9b B1): at most MAX_OPEN_LOOPS open loops, MAX_OPEN_ITERATIONS open iterations per loop, and new runs at
NEW_RUN_PER_S after a burst, so a flood can't bury the user's runs; script-only families also rank after the user's runs
in the tree's cut (api.b6b_tree). Scores (b9b review R2) come at SCORE_PER_S after a burst: the shared ingest bucket
alone let ~166 KB/s of scores through (the store cap in ~50 min); at SCORE_PER_S the worst sustained rate is ~8 KB/s
(the cap in ~16 h of a flood that never stops), recorded as an open question.
The run keys live in memory: after a collector restart a client's open runs can't be scored or ended any more (they go
stale like any silent run and end up in Older).
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable

from . import projections, schema

ROUTE = "/ingest/report"
MAX_BODY = 8192  # one score with 32 metrics and 32 checks at their longest names fits in under 6 KB
POOL = "report"
QUEUE_CAP = 256
MAX_RUNS_KEPT = 4096  # run keys kept (the oldest go first: their runs can no longer be scored)
MAX_SCORES_PER_RUN = 1000
# b9b B1 (stage-end security review): any ingest-token holder may create script runs, so their number and pace are
# bounded like the hook route's made-up sessions (FLAGGED_PER_S): open loops, open iterations per loop, and new runs of
# either kind per second. Without these, 600 runs in 15 s pushed every real run out of the tree, and a sustained flood
# filled the store cap (whose prune drops the oldest runs: the user's).
MAX_OPEN_LOOPS = 8  # loops (runs with no parent) not yet ended
MAX_OPEN_ITERATIONS = 4  # iterations of one loop not yet ended
NEW_RUN_BURST = 20  # report_run answers at once ...
NEW_RUN_PER_S = 0.2  # ... then one every 5 s
SCORE_BURST = 200  # b9b review R2: report_score answers at once ...
SCORE_PER_S = 2.0  # ... then two a second (a 120-item iteration's scores in about a minute)
# b9b P1 (planner code review): a crashed or interrupted client never ends its runs, so a run holds its open slot only
# while it reports: one with no report (its own, or a new iteration's under it) for this long no longer counts as open.
# The same threshold after which the board moves a quiet run to Older (projections.STALE_IDLE_S, 6 h); ending a run, or
# a collector restart (the keys live in memory), frees it sooner.
OPEN_QUIET_S = projections.STALE_IDLE_S
SOURCE_KIND = "script.client"
AUTH = "ingest-token"
ADAPTER_VERSION = "1.0.0"
OUTCOMES = frozenset({"success", "fail", "cancelled"})
RUN_KEYS = frozenset({"op", "name", "parent", "parent_key", "harness"})
SCORE_KEYS = frozenset({"op", "run", "run_key", "dataset_id", "dataset_version", "split", "metrics", "checks", "primary",
                        "direction", "item_key", "slice", "artifact"})
END_KEYS = frozenset({"op", "run", "run_key", "outcome"})
HARNESS_KEYS = frozenset({"harness_version", "parent_version", "files", "added", "removed"})
ARTIFACT_KEYS = frozenset({"path", "hash"})
RUN_KEY_RX = re.compile(r"[0-9a-f]{64}")
RESERVED_DATASETS = frozenset({"stage-end-checks"})  # the collector's own checks: never a client's
ERRORS = {"bad request": 400, "refused": 403, "run ended": 409, "score cap": 429, "iteration cap": 429,
          "open cap": 429, "rate limited": 429, "busy": 503, "shutting down": 503}


class Refused(Exception):
    def __init__(self, error: str):
        super().__init__(error)
        self.error, self.status = error, ERRORS[error]


class _Run:
    __slots__ = ("mac", "run_id", "root", "parent", "scores", "children", "ended", "client", "last")

    def __init__(self, mac: bytes, run_id: str, root: str, parent: str | None):
        self.mac, self.run_id, self.root, self.parent = mac, run_id, root, parent
        self.scores = self.children = 0
        self.ended = False
        self.last = 0.0  # b9b P1: the monotonic time of its newest report (set by ScriptReports)


def _is_str(value, rx: re.Pattern) -> bool:
    return isinstance(value, str) and rx.fullmatch(value) is not None


class ScriptReports:
    """The report route's state (run keys, counts) and its queue to the writer. Thread-safe; numbers and fixed labels only
    in its counters."""

    def __init__(self, salt, *, now_ts: Callable[[], str], secret: bytes | None = None, queue_cap: int = QUEUE_CAP,
                 mono: Callable[[], float] = time.monotonic):
        self.salt = salt
        self.now_ts = now_ts
        self._secret = secret or secrets.token_bytes(32)  # never stored: the keys die with the process
        self._runs: collections.OrderedDict[str, _Run] = collections.OrderedDict()
        self._queue: collections.deque = collections.deque()
        self._cap = queue_cap
        self._lock = threading.Lock()
        self._wake_pending = False
        self._mono = mono
        self._tokens, self._at = float(NEW_RUN_BURST), mono()  # (lock held) the new-run bucket
        self._score_tokens, self._score_at = float(SCORE_BURST), mono()  # (lock held) the score bucket (review R2)
        self.counts = {"runs": 0, "scores": 0, "ends": 0, "refused": 0, "iteration_cap": 0, "score_cap": 0,
                       "queue_full": 0, "evicted": 0, "open_cap": 0, "rate_limited": 0}

    # --- handler threads ----------------------------------------------------------------------------------------------------
    def handle(self, body) -> tuple[int, dict, bool]:
        """(status, answer, wake): one report. Every refusal is one fixed error; nothing from the body is echoed."""
        try:
            if not isinstance(body, dict):
                raise Refused("bad request")
            with self._lock:  # room first, so a refusal for a full queue changes no state
                if len(self._queue) + 3 > self._cap:
                    self.counts["queue_full"] += 1
                    raise Refused("busy")
            op = body.get("op")
            if op == "report_run":
                answer, events = self._run(body)
            elif op == "report_score":
                answer, events = self._score(body)
            elif op == "report_end":
                answer, events = self._end(body)
            else:
                raise Refused("bad request")
            wake = self._offer(events)
            return 200, answer, wake
        except Refused as refused:
            with self._lock:
                self.counts["refused"] += 1
                if refused.error == "iteration cap":
                    self.counts["iteration_cap"] += 1
                elif refused.error == "score cap":
                    self.counts["score_cap"] += 1
                elif refused.error == "open cap":
                    self.counts["open_cap"] += 1
                elif refused.error == "rate limited":
                    self.counts["rate_limited"] += 1
            return refused.status, {"error": refused.error}, False

    def _mac(self, key: str) -> bytes:
        return hmac.new(self._secret, key.encode("ascii"), hashlib.sha256).digest()

    def _owned(self, run: object, key: object) -> _Run:
        """(lock held) The run this client created: its uuid and its run key. Unknown and wrong key look the same."""
        found = self._runs.get(run) if isinstance(run, str) and schema.UUID_RX.fullmatch(run) else None
        if found is None or not isinstance(key, str) or not RUN_KEY_RX.fullmatch(key) \
                or not hmac.compare_digest(found.mac, self._mac(key)):
            raise Refused("refused")
        self._runs.move_to_end(run)  # least recently used: a loop in use is the last to go
        found.last = self._mono()  # b9b P1: a report keeps its slot
        return found

    def _evict(self) -> None:
        """(lock held) Down to MAX_RUNS_KEPT: ended runs first (oldest use first), then the least recently used."""
        while len(self._runs) > MAX_RUNS_KEPT:
            ended = next((k for k, r in self._runs.items() if r.ended), None)
            if ended is not None:
                del self._runs[ended]
            else:
                self._runs.popitem(last=False)
            self.counts["evicted"] += 1

    def _take_new_run(self) -> None:
        """(lock held) One token from the new-run bucket, or Refused("rate limited"). Taken last, after every other
        check, so a refused report costs none."""
        now = self._mono()
        self._tokens = min(float(NEW_RUN_BURST), self._tokens + max(0.0, now - self._at) * NEW_RUN_PER_S)
        self._at = now
        if self._tokens < 1.0:
            raise Refused("rate limited")
        self._tokens -= 1.0

    def _take_score(self) -> None:
        """(lock held) One token from the score bucket, or Refused("rate limited"); taken last, like _take_new_run."""
        now = self._mono()
        self._score_tokens = min(float(SCORE_BURST),
                                 self._score_tokens + max(0.0, now - self._score_at) * SCORE_PER_S)
        self._score_at = now
        if self._score_tokens < 1.0:
            raise Refused("rate limited")
        self._score_tokens -= 1.0

    def _event(self, etype: str, run: _Run, native: str, data: dict, *, link: str | None = None) -> dict:
        ts = self.now_ts()
        return schema.build_event(etype, agent_kind=schema.AGENT_KIND_SCRIPT, native_key=native, ts=ts, observed_ts=ts,
                                  run_id=run.run_id, parent_run_id=run.parent, root_run_id=run.root, link=link,
                                  data={k: v for k, v in data.items() if v is not None}, source_kind=SOURCE_KIND,
                                  adapter_version=ADAPTER_VERSION, auth=AUTH)

    def _run(self, body: dict) -> tuple[dict, list]:
        if set(body) - RUN_KEYS or "name" not in body or not _is_str(body["name"], schema.LABEL_RX) \
                or ("parent" in body) != ("parent_key" in body):
            raise Refused("bad request")
        harness = body.get("harness")
        if harness is not None and (not isinstance(harness, dict) or set(harness) - HARNESS_KEYS
                                    or "harness_version" not in harness):
            raise Refused("bad request")
        script_id = str(uuid.uuid4())  # the collector's, never the client's (H5)
        run_key = secrets.token_hex(32)
        run_id = schema.make_run_id(schema.AGENT_KIND_SCRIPT, script_id)
        with self._lock:
            parent = None
            if "parent" in body:
                parent = self._owned(body["parent"], body["parent_key"])  # an ingest script run this client created
                if parent.ended:
                    raise Refused("run ended")
                if parent.parent is not None:  # one level only: an iteration is never a loop (caps the family)
                    raise Refused("bad request")
                if parent.children >= schema.MAX_ITERATIONS:
                    raise Refused("iteration cap")
            siblings = parent.run_id if parent is not None else None
            now = self._mono()
            open_runs = sum(1 for r in self._runs.values()
                            if not r.ended and r.parent == siblings and now - r.last < OPEN_QUIET_S)
            if open_runs >= (MAX_OPEN_ITERATIONS if parent is not None else MAX_OPEN_LOOPS):
                raise Refused("open cap")  # b9b B1: end a run (report_end) before opening another
            self._take_new_run()
            run = _Run(self._mac(run_key), run_id, parent.root if parent else run_id, parent.run_id if parent else None)
            run.last = now
            link = "iteration" if parent is not None else None
            events = [self._event("run.started", run, f"run:{run_id}:started",
                                  {"session_id": script_id, "script_name": body["name"]}, link=link),
                      self._event("run.status", run, f"run:{run_id}:working", {"status": "working"}, link=link)]
            if harness is not None:
                try:
                    events.append(self._event("harness.proposed", run, f"run:{run_id}:harness.proposed", dict(harness),
                                              link=link))
                except schema.SchemaError:
                    raise Refused("bad request") from None
            if parent is not None:
                parent.children += 1
            self._runs[script_id] = run
            self._evict()
            self.counts["runs"] += 1
        return {"ok": True, "run": script_id, "run_key": run_key}, events

    def _score(self, body: dict) -> tuple[dict, list]:
        if set(body) - SCORE_KEYS or not {"run", "run_key", "dataset_id", "metrics"} <= set(body):
            raise Refused("bad request")  # (a `source`, an immutable_hash or anything else is refused here)
        if not _is_str(body["dataset_id"], schema.DATASET_ID_RX) or body["dataset_id"] in RESERVED_DATASETS:
            raise Refused("bad request")
        item = body.get("item_key")
        if item is not None and not _is_str(item, schema.SHA256_HEX_RX):
            raise Refused("bad request")
        artifact = body.get("artifact")
        if artifact is not None and (not isinstance(artifact, dict) or set(artifact) - ARTIFACT_KEYS
                                     or "path" not in artifact):
            raise Refused("bad request")
        data = {"source": "client", "dataset_id": body["dataset_id"], "dataset_version": body.get("dataset_version"),
                "split": body.get("split"), "metrics": body["metrics"], "checks": body.get("checks"),
                "primary": body.get("primary"), "direction": body.get("direction"),
                "item_key": self.salt.hash("score-item:" + item) if item is not None else None,  # HMACed with the salt
                "slice": body.get("slice"),
                "artifact_path": artifact.get("path") if artifact else None,
                "artifact_hash": artifact.get("hash") if artifact else None}
        with self._lock:
            run = self._owned(body["run"], body["run_key"])
            if run.ended:
                raise Refused("run ended")
            if run.scores >= MAX_SCORES_PER_RUN:
                raise Refused("score cap")
            try:
                event = self._event("eval.score", run, f"run:{run.run_id}:score:{run.scores}", data,
                                    link="iteration" if run.parent else None)
            except schema.SchemaError:
                raise Refused("bad request") from None
            self._take_score()  # b9b review R2
            run.scores += 1
            self.counts["scores"] += 1
        return {"ok": True}, [event]

    def _end(self, body: dict) -> tuple[dict, list]:
        if set(body) != END_KEYS or body["outcome"] not in OUTCOMES:
            raise Refused("bad request")
        with self._lock:
            run = self._owned(body["run"], body["run_key"])
            if run.ended:
                raise Refused("run ended")
            run.ended = True
            self.counts["ends"] += 1
            event = self._event("run.ended", run, f"run:{run.run_id}:ended", {"outcome": body["outcome"]},
                                link="iteration" if run.parent else None)
        return {"ok": True}, [event]

    def _offer(self, events: list) -> bool:
        with self._lock:
            self._queue.extend(events)  # (room was checked first: at most 3 events per report)
            wake, self._wake_pending = not self._wake_pending, True
            return wake

    # --- the writer thread --------------------------------------------------------------------------------------------------
    def drain(self) -> list[dict]:
        with self._lock:
            self._wake_pending = False
            items = list(self._queue)
            self._queue.clear()
            return items

    def snapshot(self) -> dict:
        with self._lock:
            return {**self.counts, "queued": len(self._queue), "runs_kept": len(self._runs)}
