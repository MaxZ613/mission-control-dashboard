// 5.2 TQ: the Node side of the one-heavy-test-run-at-a-time queue (tools/test_queue.py holds the rules and the slot).
// A heavy Node run (a Playwright pass of more than one spec, `pnpm verify`) calls takeSlot() before it starts anything
// that uses a port or the CPU. The slot's holder is THIS process: when it ends, the slot is free, however it ended.
import { spawnSync } from "node:child_process";
import os from "node:os";
import path from "node:path";
import { findPython, repoRoot } from "./lib.mjs";

export const ENV_OFF = "MC_TEST_QUEUE";
export const ENV_SLOT = "MC_TEST_QUEUE_SLOT";
const QUEUE_PY = path.join(repoRoot, "tools", "test_queue.py");
// flags of `playwright test` that take a value as the next argument
const VALUED = new Set([
  "-c",
  "--config",
  "-g",
  "--grep",
  "--grep-invert",
  "--project",
  "-j",
  "--workers",
  "--reporter",
  "--retries",
  "--repeat-each",
  "--shard",
  "--timeout",
  "--output",
  "--max-failures",
]);

/**
 * Whether the arguments of `playwright test` make a heavy run: anything but exactly one spec file. No file argument
 * is the whole suite; two or more files are heavy; one argument that is not a spec file (a filter that may match many)
 * is heavy; `--list` runs nothing.
 * @param {string[]} argv
 */
export function isHeavyPlaywright(argv) {
  const at = argv.indexOf("test");
  if (at < 0) return false; // not `playwright test` (a worker process, show-report, install ...): nothing to queue
  const rest = argv.slice(at + 1);
  if (rest.includes("--list")) return false;
  const files = [];
  for (let i = 0; i < rest.length; i += 1) {
    const arg = rest[i];
    if (arg.startsWith("-")) {
      if (VALUED.has(arg)) i += 1; // (--flag=value carries its value and is not in the set)
      continue;
    }
    files.push(arg);
  }
  return !(files.length === 1 && /\.(spec|test)\.[cm]?[jt]sx?(:\d+)*$/.test(files[0]));
}

/** 5.3 E4 fix 1: cores `pnpm verify` asks the queue for (format, typecheck, lint and Vitest's coverage pool). */
export const VERIFY_CORES = 4;
/** The web servers (Vite and the demo server) and the shared browser beside a Playwright pass's workers. */
export const SERVER_CORES = 1;
/** The `workers` of playwright.config.ts (one: restart.spec.ts replaces the shared demo server). */
export const CONFIG_WORKERS = 1;

/**
 * 5.3 E4 fix 1: the workers of `playwright test` from its arguments (`--workers N`, `--workers=N`, `-j N`, `-j=N`; a
 * percentage is of the logical cores, rounded down as Playwright does), else the config's. Anything unreadable counts as the config's.
 * @param {string[]} argv
 * @param {number} [configured]
 * @param {number} [cpus]
 */
export function playwrightWorkers(argv, configured = CONFIG_WORKERS, cpus = os.cpus().length || 4) {
  // the same walk as isHeavyPlaywright: after `test`, the value of any other VALUED flag is skipped (review 4)
  const at = argv.indexOf("test");
  const rest = at < 0 ? argv : argv.slice(at + 1);
  let text = null;
  for (let i = 0; i < rest.length; i += 1) {
    const arg = rest[i];
    if (arg === "--workers" || arg === "-j") {
      text = rest[i + 1] ?? null;
      i += 1;
    } else if (arg.startsWith("--workers=")) text = arg.slice("--workers=".length);
    else if (arg.startsWith("-j=")) text = arg.slice(3);
    else if (VALUED.has(arg)) i += 1;
  }
  if (text === null) return configured;
  const percent = /^(\d+)%$/.exec(text);
  // Playwright's own rule for a percentage: of the logical cores, rounded down, at least one
  if (percent) return Math.max(1, Math.floor((cpus * Number(percent[1])) / 100));
  return /^\d+$/.test(text) && Number(text) > 0 ? Number(text) : configured;
}

/**
 * 5.3 E4 fix 1: the cores a Playwright pass asks the queue for: its workers plus the servers and browser beside them.
 * @param {string[]} argv
 */
export function playwrightCores(argv, configured = CONFIG_WORKERS, cpus = os.cpus().length || 4) {
  return playwrightWorkers(argv, configured, cpus) + SERVER_CORES;
}

/**
 * 5.3 E4 fix 1: `queued.mjs`'s arguments: `[--cores N] <label> <command...>`. A bad --cores value is an error.
 * @param {string[]} args
 * @returns {{ cores: number | undefined, label: string | undefined, command: string[] }}
 */
export function parseQueuedArgs(args) {
  let cores;
  let rest = args;
  if (rest[0] === "--cores") {
    if (!/^\d+$/.test(rest[1] ?? "") || Number(rest[1]) < 1)
      throw new Error("--cores needs a whole number above 0");
    cores = Number(rest[1]);
    rest = rest.slice(2);
  }
  const [label, ...command] = rest;
  return { cores, label, command };
}

/**
 * The test queue's acquire command line (after the Python path). No cores: the whole budget, the old one slot.
 * @param {string} label
 * @param {number} pid
 * @param {number | undefined} cores
 */
export function acquireArgs(label, pid, cores) {
  const args = [QUEUE_PY, "acquire", "--owner-pid", String(pid), "--label", label];
  if (cores !== undefined) args.push("--cores", String(cores));
  return args;
}

/**
 * Put this process at below-normal priority (the user's own apps go first); workers, browsers and children inherit it.
 * Skipped when MC_TEST_PRIORITY=normal. Never throws.
 * @returns {boolean} whether it was lowered
 */
export function lowerPriority(env = process.env) {
  if (env.MC_TEST_PRIORITY === "normal") return false;
  try {
    os.setPriority(0, os.constants.priority.PRIORITY_BELOW_NORMAL);
    return true;
  } catch {
    return false;
  }
}

/**
 * Wait for (and take) the heavy-run slot for this process. Skipped when MC_TEST_QUEUE=0 or a live parent run holds it
 * (MC_TEST_QUEUE_SLOT). On a take, sets MC_TEST_QUEUE_SLOT in process.env (workers and children inherit it) and
 * frees the slot at exit. The waiting lines come from the Python side, on this process's stderr. If the queue itself
 * cannot run (no Python, a crash), the run goes ahead unqueued with one warning: a broken queue never blocks a test run.
 * 5.3 E4 fix 1: `cores` is what the run uses (Playwright's workers plus its servers, VERIFY_CORES for `pnpm verify`);
 * without it the run takes the whole budget, the old one slot.
 * @returns {boolean} whether a slot was taken
 */
export function takeSlot(label, { env = process.env, pid = process.pid, cores = undefined } = {}) {
  if (env[ENV_OFF] === "0") return false;
  let python;
  try {
    python = findPython().path;
  } catch {
    return false;
  }
  const done = spawnSync(python, acquireArgs(label, pid, cores), {
    cwd: repoRoot,
    env: { ...env },
    encoding: "utf8",
    stdio: ["ignore", "pipe", "inherit"],
  });
  if (done.status !== 0) {
    process.stderr.write("test queue: could not take the heavy-run slot, going ahead without it\n");
    return false;
  }
  if (done.stdout.trim() !== "taken") return false;
  process.env[ENV_SLOT] = String(pid);
  process.once("exit", () => {
    spawnSync(python, [QUEUE_PY, "release", "--owner-pid", String(pid)], {
      cwd: repoRoot,
      env: { ...env }, // the same queue folder the take used (MC_TEST_QUEUE_DIR)
      stdio: "ignore",
    });
  });
  return true;
}
