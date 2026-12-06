# How it was built

One person directed a team of Claude Code agents. Almost all of the code, tests and reviews were written by agents;
the person wrote the plans' goals, made the decisions only they could make, approved every launch with Windows Hello,
and did the hand checks.

## The workflow
1. A **planner session** writes the stage plan and a brief for each step: the goal, the files it owns, the contracts
   it must keep, the tests, and a machine-checkable "done when".
2. An **implementer agent** builds the step in its own git worktree and never commits, pushes or switches branches.
   It runs a fresh reviewer agent on its own diff before reporting.
3. The planner reviews the report and the diff at once; high-risk steps (security gates, the trust line) get a second
   fresh reviewer. Then there is **one fix round** with every accepted finding.
4. The **planner commits and merges** into the stage branch and re-runs the full suite and the affected end-to-end
   tests on the merged result.
5. At the **stage end**, before a tag: the full suite, `pnpm verify`, every planted bug (mutation checks), three
   single-role reviewers (security, edge cases, plain words), a red-team run (an adversary agent tries to raise a
   loop's score without solving the task, or to get past the Hello trust line), a chaos run (a collector killed
   mid-write, torn files, a stale lock, a clock jump), and a soak with real agents.
6. **The user** decides merges to `main` and pushes, approves every launch and promotion with Windows Hello, and
   does the hand checks. Everything outward-facing waits for them.

Rules that kept it honest:
- **Extend, don't patch around:** find the existing mechanism and extend it; one contract per concern, written down
  once. Reviewers flag any parallel copy.
- **Friction becomes a test:** every bug the user ran into by hand got a test that replays it.
- **Real numbers:** reports give pass and fail counts and say what was not run, and why.

## The numbers (stage 5.2 end, December 2026)

| Check | Result |
|---|---|
| Backend tests, full suite on the merged code | 12,105 passed; 4 failed under heavy load, of which 3 pass alone and 1 was a test bug, fixed |
| Front end (`pnpm verify`: Prettier, types, ESLint, Vitest) | passes; 97.1% of statements, 91.2% of branches covered |
| Planted bugs (mutation checks), split over two PCs | 5,476 run, 4,926 caught, none survived; 550 not settled (too slow for a whole-suite run under load, or caught only by a load-sensitive test) |
| Real-agent soak, 60 minutes | 7,167 of 7,168 answers correct, no collector restart; memory over its old budget (111 MB of 80, flat), now being capped |

## Real bugs the checks caught
- **The desktop app could not sign the new loop routes.** The browser signer has no allowlist, so the loop pages
  worked in unit and end-to-end tests but would have failed in the real app. A route-parity test now checks behaviour,
  not source text.
- **The collector used about 100 MB against an 80 MB budget.** It kept per-run details it never read; the stage-end
  budget check caught it and it dropped to about 53 MB.
- **A flood of failing script runs could push approvals out of the alerts.** Found in the planner's whole-stage
  review and fixed.
- **`git archive` exports a committed symlink.** A spike found it; the grader export now writes each file from
  `git cat-file` and refuses anything that isn't a regular file, so the loop repository's own git settings never run.
- **The unseen-look limit could start again at zero** (after a damaged state file or a salt reset), which would let a
  loop peek at its held-out items more often than allowed. Found by the stage-end security reviewer; the limit now
  takes the highest of the state file and the lineage record, and refuses to launch on an unreadable state.
- **A loop that can't show a gain.** The first real measurement scored 1.0 before any loop ran, so the task was made
  harder before its first real loop.

## Known limits
- An agent that is already allowed to run any command can do whatever the user can; Windows Hello stops agents with
  limited tools from climbing to launches, not that.
- Some planted bugs sit in code that only runs in child processes, so checking them needs the whole suite; making
  those cheap is the next stage's test-speed work.
