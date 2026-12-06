/*
 * wi-i: real summary strings, one per kind, laid out exactly as the collector's builders write them (core/agents/
 * launcher.py: summary_text, _prepare_job, _prepare_restart, _request_lines, the settings change; loop_wiring.py: the
 * loop launch). Test data only (summarySections.test.ts and SummaryView.test.tsx).
 */

/** A task launch (summary_text), privacy off, a new worktree. */
export const TASK_SUMMARY = [
  "Template: Implementer (implementer), version 0123456789ab",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: no",
  "Repository: Orion (id h:7a6b5c4d3e2f1a0b)",
  "Repository path: C:\\work\\orion",
  "Launch repos changed since last launch: no",
  `Base commit: ${"c".repeat(40)}`,
  "Branch: mc/implementer-1b2c3d4e (a new worktree)",
  "Model: opus",
  "Permission mode: acceptEdits",
  "Tool allowed: Read",
  "Tool allowed: Edit(**/*.ts)",
  "Always denied: edits under .claude/ (here, in your home folder and anywhere else), to any settings*.json and to .git (anywhere) or your git config",
  "Safety rule: Edit(//**/.claude/**)",
  "Max turns: 120",
  "This run may run commands",
  "MCP servers: none (--strict-mcp-config)",
  "Params: brief_path=docs/briefs/b1.md, slot=4",
  "Resumes launch: no",
  "Limits: 120 min wall clock; at most 3 launched runs at once",
  "Board hooks: on",
].join("\n");

/** A saved job (_prepare_job), the real environment, from the export. */
export const JOB_SUMMARY = [
  "Job: Real-agent soak (soak), version 555555555555; a saved job, no model",
  "About: Watches the running dashboard and collector for the minutes you pick while you use agents, and records only counts, timings, CPU and RAM; starts no agent.",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: first launch",
  "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
  `Code: the dashboard's committed code at ${"a".repeat(40)}, exported blob by blob (each checked against the commit, read-only) into a private folder (deleted at the end); never the working tree`,
  "Folder: %LOCALAPPDATA%\\MissionControl\\launch\\job-1\\code",
  "Environment: real. Runs with your real profile: it can read the app secret (USERPROFILE, LOCALAPPDATA and APPDATA are yours; the rest is built new from an allowlist)",
  "The interpreter and its packages (the venv below) are not pinned by any commit",
  "Params: minutes 59; api 8123 (the app's port: found from its own signed request, checked with a signed health answer)",
  "Command 1 (soak; check json_summary; in .; timeout 3840 s = minutes x 60 s + 300 s):",
  "  > python.exe -I -S tools/agents_soak.py --minutes 59 --api http://127.0.0.1:8123 --out summary-0.json",
  "Programs: python %PY%; node %NODE%; git %GIT%; pnpm %PNPM%",
  "The allowlists cover only the top-level programs above, not what they run",
  "Time: the commands' timeouts 3840 s plus 300 s; wall limit 7200 s; at most 3 launched runs at once (this one counts)",
  "Results: exit codes, counts and the job's summary file (allowlisted numbers only, read then deleted); output is never kept",
].join("\n");

/** The same kind of job in the sandbox, in a new worktree. */
export const SANDBOX_JOB_SUMMARY = [
  "Job: Full test run (full-tests), version 666666666666; a saved job, no model",
  "About: Runs the full pytest suite in a new worktree at the commit you pick; the worktree and its branch stay after the run.",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: no",
  "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
  `Code: a new worktree at commit ${"a".repeat(40)} (branch mc/job-1a2b3c4d); the code under test is that commit's and can run anything you can (any-command class)`,
  "Worktree: %LOCALAPPDATA%\\MissionControl\\worktrees\\h-7a6b5c4d3e2f1a0b\\mc-1a2b3c4d (it and its branch stay after the run, like every launch's)",
  "Environment: sandbox, built new from an allowlist (tool folders, the Windows folder, a temp home)",
  "Params: none",
].join("\n");

/** The collector restart (_prepare_restart). */
export const RESTART_SUMMARY = [
  "Job: Restart the collector (restart-collector), version 777777777777; a dashboard job, no model",
  "About: Stops the collector and lets its logon task start it again; running agents keep going and are picked up again.",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: first launch",
  "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
  "What happens: the collector stops; its logon task starts it again; running agents keep going (they are picked up again); the result shows on this run (for example: Restarted: ok, 14 s)",
  "Logon task: MissionControlCollector (registered and current)",
  "Helper: started by its own task, MissionControlRestart, outside the collector's job (registered with autostart, on demand only); it never stops anything itself",
  "The task runs: %PY% -I tools\\restart_helper.py --request %LOCALAPPDATA%\\MissionControl\\restart-request.json (no window)",
  "Its fixed values, in a request file the helper reads once and deletes (refused when over 60 s old): this collector's pid 4242 (started 2026-11-23 09:00:00), the logon task, port 8000, the result file",
  "Result file: %LOCALAPPDATA%\\MissionControl\\restart-result.json",
  "Request file: %LOCALAPPDATA%\\MissionControl\\restart-request.json",
  "Runs from: %USERPROFILE%\\Dashboard (the collector's own checkout, not an export at the ref)",
  "It waits up to 30 s for this collector to exit and up to 30 s for the logon task's old instance to end, starts the logon task once, then waits up to 60 s for a signed answer from a new collector",
  "Nothing else runs: no commands, no params; no run is stopped (the restart is refused while one would be)",
].join("\n");

/** A launch request (_request_lines, then the task launch's summary), privacy off: the brief's first lines too. */
export const REQUEST_SUMMARY = [
  "Requested by an agent: made 2026-11-16T11:55:00.000Z; the brief may have been written by an agent",
  "Request: 3c4d5e6f-0000-4000-8000-0000000000e1",
  "Claimed session: 00000001-0000-4000-8000-000000000001",
  "Brief blob: 89abcdef0123; last changed in 0123456789ab at 2026-11-19T09:00:00+00:00",
  "Brief (first lines):",
  "  | # Demo brief: do the thing",
  "  | Model: haiku (a line an agent wrote: never the headline's)",
  TASK_SUMMARY,
].join("\n");

/** A launch settings change (the settings summary), no callout. */
export const SETTINGS_SUMMARY = [
  "Launch settings change (needs Windows Hello)",
  "Change: allow launch requests",
  "Launch requests: off -> on (an agent may ask; you approve each with Windows Hello)",
  "Limits: runs at once 3 -> 3; minutes per run 120 -> 120; cost alert $30.00/h -> $30.00/h",
  "After the change: template ref HEAD; 1 launch repos",
  "  Repo: Orion (id h:7a6b5c4d3e2f1a0b)",
  `Settings digest: ${"f".repeat(64)}`,
].join("\n");

/** A settings change with a callout (a repo not in the last approved settings). */
export const SETTINGS_CALLOUT_SUMMARY = [
  "Launch settings change (needs Windows Hello)",
  "Change: approve the current settings",
  "Not approved before: Vega (id h:0a1b2c3d4e5f6a7b) at C:\\work\\vega",
  "After the change: template ref HEAD; 2 launch repos",
  `Settings digest: ${"f".repeat(64)}`,
].join("\n");

/**
 * A loop launch, exactly as loop_wiring.launch_summary writes it at privacy off (header line first, then the plain
 * sentence, the technical lines under "Technical:" at the end; a grader changed since the last approved pin, so one
 * indented line per changed file: `  <path> (<size> bytes, <author date>)`). Three of the paths look like keyed lines, as crafted grader file names could (second review R-I-3): they must never feed the headline.
 */
export const LOOP_SUMMARY = [
  "Start an improvement loop (needs Windows Hello)",
  "It runs no agent-written code: the writer model only edits harness/ files, and the grader scores them.",
  "Loop: Schedule the week (calendar, run 1a2b3c4d)",
  "Repository: mc-loop-calendar (id h:1a2b3c4d5e6f7a8b)",
  `Start version: 1 at commit ${"0123456789ab".repeat(3).slice(0, 40)}`,
  "Tries: 10, best of 1; stop after 4 versions in a row are rejected by the rules; cost cap $8.00; time limit 4 h (Settings)",
  "Models: writer sonnet, grader haiku",
  "Setup, first: score version 1 once on the practice days, 3 times on the check days (to measure the noise) and once on the unseen days",
  "Runs per version: 1 on the unseen days",
  "Cost estimate (list prices): setup about $0.65; each try at most about $0.71, of which $0.05 is the unseen days (1 x $0.05)",
  `Grader pin: ${"1".repeat(40)} (grader hash 0123456789abcdef)`,
  "Grader changed since the last approved pin: 4 files",
  "  immutable/eval.py (2048 bytes, 2026-11-20T10:00:00+00:00)",
  "  Decision: approve version 9 (12 bytes, 2026-11-20T10:00:00+00:00)",
  "  Branch: x (12 bytes, 2026-11-20T10:00:00+00:00)",
  "  Environment: real. x (12 bytes, 2026-11-20T10:00:00+00:00)",
  "Technical:",
  "Class: no commands. The writer only reads and edits harness/; the grader runs the frozen grader.",
  "Model calls: the writer's (the loop-proposer template), and the grader's model_call.py; each carries MC_LOOP_RUN.",
  "Templates: loop-proposer 0123456789abcdef; loop template version fedcba9876543210",
  "Export: each file is written from git cat-file, so the loop repo's own git settings never run.",
  "Writer rules: dontAsk; allow Read, Glob, Grep in its own folder only, Write(harness/**), Edit(harness/**); no commands, web or agents.",
].join("\n");

/** A settings hand-edit approval (settings_summary with the last approved doc): six repos, a ref, requests on. */
export const SETTINGS_HAND_EDIT_SUMMARY = [
  "Launch settings change (needs Windows Hello)",
  "Change: approve the current settings",
  "Template ref: HEAD -> refs/heads/v2-frontend",
  "Launch requests: off -> on (an agent may ask for a launch; each one still needs your Windows Hello)",
  "Limits: runs at once 3 -> 5; minutes per run 120 -> 240; cost alert $30.00/h -> $30.00/h",
  "Template ref last approved: HEAD",
  "Limits last approved: runs at once 3; minutes per run 120; cost alert $30.00/h",
  "Not approved before: Vega (id h:0a1b2c3d4e5f6a7b) at C:\\work\\vega",
  "Not approved before: Lyra (id h:1b2c3d4e5f6a7b8c) at C:\\work\\lyra",
  "After the change: template ref refs/heads/v2-frontend; 6 launch repos",
  "  Repo: Orion (id h:7a6b5c4d3e2f1a0b) at C:\\work\\orion",
  "  Repo: Vega (id h:0a1b2c3d4e5f6a7b) at C:\\work\\vega",
  "  Repo: Lyra (id h:1b2c3d4e5f6a7b8c) at C:\\work\\lyra",
  "  Repo: Mission Control (id h:2c3d4e5f6a7b8c9d) at C:\\work\\dashboard",
  "  Repo: Atlas (id h:3d4e5f6a7b8c9d0e) at C:\\work\\atlas",
  "  Repo: Nova (id h:4e5f6a7b8c9d0e1f) at C:\\work\\nova",
  `Settings digest: ${"f".repeat(64)}`,
].join("\n");

/**
 * A loop promotion decision, exactly as loop_wiring.card_summary writes it: nothing runs. C9: the "Unseen looks:" line
 * is the live count, with the count when the card was made added because a later try looked again.
 */
export const DECISION_SUMMARY = [
  "Change: Version 3 beat version 1 on 12 unseen days by more than the noise",
  "Decision: approve version 3",
  "Loop: Schedule the week (run 1a2b3c4d)",
  "Repository: mc-loop-calendar",
  "Evidence: +0.070 against version 1 on 12 unseen days; it needed more than +-0.037 to count",
  "Unseen looks: the unseen days have been scored 3 times under this grader pin (2 times when this card was made)",
  "Cost to find: $1.70",
  `Commit: ${"b".repeat(40)}`,
  `Grader pin: ${"1".repeat(40)}`,
].join("\n");

/** wi-i2: an agent's launch request for a saved job (_request_lines without a brief, then the job's summary). */
export const JOB_REQUEST_SUMMARY = [
  "Requested by an agent: made 2026-11-23T08:00:00.000Z; the brief may have been written by an agent",
  "Request: 3c4d5e6f-0000-4000-8000-0000000000e2",
  "Claimed session: none given",
  JOB_SUMMARY,
].join("\n");

/** wi-i2: the stage-end checks (_prepare_script), a script with its About line right after the title line. */
export const SCRIPT_SUMMARY = [
  "Template: Stage-end checks (stage-end-checks), version 888888888888; a script, no model",
  "About: Installs the frontend packages offline, then runs pytest, pnpm verify and pnpm e2e in a new worktree at the commit the review passed.",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: no",
  "Runs code from the worktree (any-command class): the code under test is agent-written and can run anything you can",
  "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
  `Base commit: ${"c".repeat(40)} (the snapshot the passing review reviewed)`,
  "Worktree: %LOCALAPPDATA%\\MissionControl\\worktrees\\h-7a6b5c4d3e2f1a0b\\mc-checks-1a2b (a new worktree, branch mc/checks-1a2b3c4d)",
  "Command 1 (install; setup: a failure skips the rest; in frontend; timeout 300 s):",
  "  > %PNPM% install --frozen-lockfile --offline --store-dir %STORE% --package-import-method=copy",
  "Command 2 (pytest; check pytest; in .; timeout 3000 s):",
  "  > %PY% -m pytest -q",
].join("\n");
