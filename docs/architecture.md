# Architecture and design

## The problem
I run several Claude Code sessions at once: terminal sessions, the desktop app, their subagents and side sessions. In
a real-agent soak the run tree held up to 11 nodes. Reading transcripts does
not answer the questions that matter: which session is waiting for me, which is stuck, what did it cost, did the
step's tests pass. An early measurement found that over 3.6 days I answered 0 tool approvals by hand,
but about 500 finished sessions waited for my reply, with a median wait of 3.5 minutes. So the system needs:
- **structured telemetry:** typed events per run, not transcript text;
- **deterministic state:** the same events always give the same board, and a replayed or repeated event changes
  nothing;
- **automated checks:** tests on every rule, and a fixed grader for anything an agent is allowed to improve.

## Architecture (real data flow)

```mermaid
flowchart LR
  subgraph Sessions["Claude Code sessions"]
    H["hooks: 12 events<br/>(hook_forward.py)"]
    T["transcripts<br/>(adapters/claude_transcript.py)"]
    RQ["request_launch.py<br/>(an agent asks)"]
  end
  subgraph Collector["collector (background process, core/agents/collector.py)"]
    IN["signed ingest<br/>channel.py: HMAC, ±30 s, nonce cache"]
    ST[("SQLite store<br/>store.py: append-only, WAL")]
    LA["launcher<br/>launcher.py: Job Objects, caps"]
    JB["saved jobs<br/>jobs.py"]
    LR["loop runner + gates<br/>loop_runner.py, loop_wiring.py, loops.py"]
    PR["presence check<br/>presence.py: verifies Hello signatures"]
  end
  API["server.py (FastAPI, loopback)<br/>core/agents/api.py"]
  APP["Tauri app (React UI, Rust shell)<br/>holds the Windows Hello key"]

  H --> IN
  RQ --> IN
  T --> ST
  IN --> ST
  ST --> API --> APP
  APP -- "typed choice + Hello signature" --> API --> PR
  PR --> LA
  PR --> JB
  PR --> LR
  LA --> ST
  JB --> ST
  LR --> ST
```

- **Ingest.** The hooks (`core/agents/hook_settings.py` `EVENTS`) forward through `core/agents/hook_forward.py`. Each
  request carries `X-MC-Auth`, an HMAC-SHA256 over the method, path and body hash, checked against a ±30 s window and
  a nonce cache, so a replay is refused (`core/agents/channel.py`). Transcripts are read by an adapter
  (`core/agents/adapters/claude_transcript.py`).
- **Store.** An append-only SQLite log of metadata-only events, one writer and many read-only readers in WAL mode,
  capped at 500 MB and 90 days, pruned by whole runs (`core/agents/store.py`).
- **API.** `server.py` serves the app on loopback with a Host check It reads the store
  read-only and calls the collector over its signed channel (`core/agents/api.py`).
- **Acting.** A launch, a saved job, a loop start and a loop promotion all follow the same path. The app sends typed
  choices, the collector builds a summary, Windows Hello signs that summary, and the collector checks the signature
  before anything starts (`core/agents/presence.py`, `core/agents/launcher.py`, `core/agents/jobs.py`,
  `core/agents/loop_wiring.py`).

## Key trade-offs

**Numbers, names and hashes only, never content.** The store never holds a prompt, code, tool output or file path.
Every event is validated against the schema on the way in (`core/agents/schema.py`, `tests/test_agents_schema.py`).
Projects are salted hashes until the user names them (`core/agents/salt.py`). *Cost:* the dashboard can't show what an
agent said. It links to the session instead ("Open in Claude").

**Idempotent ingest and dedupe.** `append(events, cursor)` is `INSERT OR IGNORE` on a unique event id, and it commits
the read cursor in the same transaction as the events, so a crash never moves the cursor past events that weren't
stored (`core/agents/store.py`; `tests/test_agents_store.py::test_append_is_idempotent_and_counts_duplicates`). A
replayed signed request is refused (`tests/test_agents_ingest.py::test_a_replayed_request_is_refused`). *Cost:* every
event needs a stable id from its source.

**Hello-gated launches and promotions.** Nothing starts without a Windows Hello signature over the exact summary shown.
The collector verifies it with the standard library by building the full expected encoding, and refuses
forgery-shaped signatures (`core/agents/presence.py`, `tests/test_agents_b1_presence.py`,
`tests/presence_vectors.json`). Launches take typed choices only (template, brief from a list, slot, model). Agents can
only *request* a launch (`tools/request_launch.py`). Loosening or tightening the launch settings needs Hello too; only
turning launch requests off saves without it. A loop's
better version is promoted only with Hello. *Cost:* one Hello prompt per action,
with no unlock window. *Limit:* an agent already allowed to run any command can do whatever the user can;
Hello stops agents with limited tools from climbing to launches.

**The window enforces nothing.** Limits live in the collector. By default: 3 launched runs at once, 2 hours each,
and a cost-rate alert at $30/h. Changing them needs Hello. Stop ends a run through its Job Object
(`core/agents/launcher.py`). The desktop app signs only an allowlist of routes,
and a parity test keeps that list equal to the server's signed routes (`frontend/src-tauri/src/signing.rs`,
`tests/test_signable_parity.py`).

**safe_git.** A repo's own `.git/config` can name programs that git runs on a plain `git status` (an fsmonitor, a
filter driver, an external diff). The widgets' git calls go through `core/safe_git.py`, and the agents code's own git
runners use its environment and checks (`agent_env()`, `agent_check()`): an absolute git path with no shell, a new environment from an allowlist, system and global config off, hooks,
fsmonitor and protocols switched off, and a refusal ("unsafe config") for a repo whose config defines a driver
(`tests/test_safe_git.py`, `tests/test_safe_git_agents.py`).

**A frozen, pinned grader, and gates.** A loop's grader (`immutable/` plus `loop.json`) is pinned to a commit at setup
with Hello. Before every eval the collector exports it fresh at the pin and checks its tree hash, so the candidate's
own copy never runs. The proposer works in a sparse checkout without the holdout.
Each candidate passes gates in a fixed order (`core/agents/loops.py` `GATE_ORDER`; `tests/test_loops_c4.py`):
- scope: only `harness/` changed;
- tamper: the grader hash matches the pin;
- repeat: this harness hasn't been seen before;
- size budget: by default at most 400 lines per file, 1,500 in total and 200 files;
- rung: the 5A or 5B patch rules;
- hard checks: every check the eval reports passes;
- noise floor: the gain over the parent must exceed max(a fixed margin, 2σ), where σ combines the per-item standard
  error and the parent's run-to-run spread, scaled to the unseen set (`noise_floor`);
- item check (rung 5B): limits how many unseen items that passed before may now fail.

The unseen (holdout) items are scored only after the cheap gates pass. *Cost:* small real gains inside the noise are
rejected.

**Split roles and worktree isolation.** Each build step has a written brief. An implementer agent builds it in its own
git worktree and never commits. A fresh reviewer and a second reviewer check it, there is one fix round, then the
planner commits and merges and runs the affected tests on the merge. Parallel
sessions use separate demo-server port slots so their browser tests don't collide (`frontend/scripts/lib.mjs`
`ports()`). *Cost:* more review time per step. The stage reviews list what that review caught.

## Not built (to avoid overclaiming)
- No vector or semantic index. The store is SQLite. A personal context engine is planned as a separate, private
  service.
- The loop runner covers one repository's harness at a time (stage 5.1 and 5.2); wider rewrite scope is the next
  stage.
- Dashboard tool approvals were left out after a measurement found 0 manual approvals over 3.6 days.
