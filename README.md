# Mission Control Dashboard

A personal desktop dashboard that also runs, watches and gates AI coding agents.

It started as a desk dashboard (weather, markets, deadlines, news) and grew into a control room for the agents that
built it: a live board of every agent session, alerts when one needs you, Windows Hello approval before anything is
launched or promoted, and self-improving "loops" whose results only go live past a frozen grader.

Built by Max Zhou in November and December 2026, almost entirely by directing Claude Code agents through a
planner / builder / reviewer workflow (described below). Python FastAPI backend, a background collector with a SQLite
event store, and a Tauri + React desktop app.

![The dashboard with demo data](docs/screenshots/dashboard.png)

## What it is, and what it isn't

**It is:**
- the real source of a working personal tool, built and used every day on one Windows PC;
- a worked example of building software mostly by directing AI agents, with the tests, reviews and safety rails that
  took;
- runnable as a **demo with made-up data** in a few minutes (see below), with its full test suites.

**It isn't:**
- a product or a downloadable app: there's no installer, and no support or roadmap promise;
- set up for your own data out of the box. Watching your own agent sessions means installing a background collector,
  agent hooks and Windows Hello approvals, and this README doesn't walk through that;
- cross-platform. It is Windows 11 only, by design (Windows Hello, DPAPI, Task Scheduler);
- a hosted service. Nothing leaves the machine, and there are no accounts.

## What it does

### The dashboard
- **A widget grid you arrange yourself:** edit mode, saved layouts, settings per card, light and dark themes.
- **Everyday cards:** weather and forecast, markets, deadlines with a gentle countdown, news, project progress and
  test health for each repository, a pipeline log.
- **Local and private by design:** the backend listens on loopback only, checks the Host header, and every data file
  stays on the machine.

### The agents
- **A live board of every agent session** (Claude Code, the Claude desktop app, other assistants): working, idle,
  waiting for you, finished, with a run tree for sub-agents and background work, tokens and cost.
- **Attention without noise:** "Needs you" for approvals and questions, "Your turn" when a session finishes,
  "May be stuck" for runs that stall; snooze and focus mode; one chime rule shared by the app, toasts and a desk
  display.
- **Launches with a human in the loop:** saved jobs and pipelines start only after a Windows Hello approval that shows
  exactly what will run. Agents can *ask* for a launch; only the user can approve it.
- **Loops that improve a task, safely:** a loop runs candidate versions against a frozen, pinned grader on held-out
  items, and a version is promoted only if it passes the gates (a noise floor, repeat checks, a cap on how often the
  unseen items may be looked at). A/B runs, lineage and a timeline show where each gain came from.
- **The trust line:** graders, unseen items and the user's private data are kept out of an agent's reach (signed
  ingest, metadata only, separate keys for the desk and the app, Hello gates on anything destructive).

## How it was built

One person and a team of agents. A **planner** session writes each stage's plan and a brief per step. **Builder**
agents implement one step each in their own git worktree and never commit. Fresh **reviewer** agents check every step
(security, edge cases, plain words), there is one fix round, and the planner merges and re-runs the tests. Every stage
ends with the full test suite, deliberately planted bugs (mutation checks), single-role reviewers, a red-team and a
chaos run, and a soak with real agents before it is tagged.

Some numbers from the last stage end: 12,000+ backend tests, 2,900+ front-end tests with 97% statement coverage, and
about 5,500 planted bugs of which none got past the tests. See [docs/how-it-was-built.md](docs/how-it-was-built.md).

## Architecture

```
agents (Claude Code hooks, app logs) ──signed events──▶ collector ──▶ SQLite event store
                                                             │
                                  loopback, signed requests  ▼
          Tauri + React app ◀────────────────────────▶ FastAPI server (server.py, core/)
```

More in [docs/architecture.md](docs/architecture.md): the data flow, the privacy design (numbers, names and hashes
only, signed ingest, Hello gates) and the loops' frozen grader and gates.

## Running it with demo data

Requirements: Windows 11, Python 3.15, Node and pnpm (Rust only to build the desktop shell).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd frontend; pnpm install; pnpm demo
```

`pnpm demo` starts both the demo backend (`tools/demo_server.py`) and the frontend, and prints the address to open;
Ctrl+C stops both. You don't run `server.py` for the demo. The demo serves made-up data only (no accounts, no keys).

Tests: `.\.venv\Scripts\python.exe -m pytest -n 6` and, in `frontend\`, `pnpm verify`.

### A five-minute tour of the demo
1. **The dashboard:** drag cards in edit mode, switch light and dark, and open a card's settings.
2. **Agents:** the live board of (made-up) sessions. Open a run to see its tree of sub-agents and background work.
   Find a "Needs you" item, snooze it, and press "Seen" on a failed run.
3. **Launches:** open a saved job. In the real app, starting it needs a Windows Hello approval that shows exactly
   what will run; the demo shows the approval step without a real launch.
4. **Loops:** open a loop to see its candidates, the frozen grader's scores, the gates a version must pass, and the
   lineage and timeline of what was kept and why.
5. **Privacy levels:** switch the privacy setting and watch names and details fold into counts.

![Agents page with demo data](docs/screenshots/agents.png)
![A loop's results with demo data](docs/screenshots/loops.png)

## License

MIT, see [LICENSE](LICENSE).
