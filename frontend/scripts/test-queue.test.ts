import { describe, expect, it } from "vitest";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  CONFIG_WORKERS,
  ENV_SLOT,
  SERVER_CORES,
  VERIFY_CORES,
  acquireArgs,
  isHeavyPlaywright,
  lowerPriority,
  parseQueuedArgs,
  playwrightCores,
  playwrightWorkers,
  takeSlot,
} from "./test-queue.mjs";

import { findPython, repoRoot } from "./lib.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));

const argv = (...rest: string[]) => ["node", "playwright", "test", ...rest];

describe("isHeavyPlaywright (5.2 TQ)", () => {
  it("is heavy for the whole suite, several specs, a filter or a directory", () => {
    expect(isHeavyPlaywright(argv())).toBe(true);
    expect(isHeavyPlaywright(argv("--project=chromium"))).toBe(true);
    expect(isHeavyPlaywright(argv("e2e/a.spec.ts", "e2e/b.spec.ts"))).toBe(true);
    expect(isHeavyPlaywright(argv("agents"))).toBe(true);
    expect(isHeavyPlaywright(argv("e2e"))).toBe(true);
  });

  it("is light for exactly one spec file, whatever flags come with it", () => {
    expect(isHeavyPlaywright(argv("e2e/a.spec.ts"))).toBe(false);
    expect(isHeavyPlaywright(argv("--project", "chromium", "e2e/a.spec.ts"))).toBe(false);
    expect(isHeavyPlaywright(argv("-g", "a title", "e2e/a.spec.ts", "--reporter=line"))).toBe(false);
    expect(isHeavyPlaywright(argv("e2e/a.spec.ts", "--workers", "1"))).toBe(false);
  });

  it("does not count the value of a flag as a file", () => {
    expect(isHeavyPlaywright(argv("--project", "chromium"))).toBe(true);
    expect(isHeavyPlaywright(argv("-g", "x.spec.ts", "e2e/a.spec.ts"))).toBe(false);
  });

  it("is light when it is not `playwright test` at all: a worker process, show-report", () => {
    expect(isHeavyPlaywright(["node", "C:/x/playwright/lib/common/process.js"])).toBe(false);
    expect(isHeavyPlaywright(["node", "playwright", "show-report"])).toBe(false);
  });

  it("takes a spec argument with a line number as one spec file", () => {
    expect(isHeavyPlaywright(argv("e2e/a.spec.ts:12"))).toBe(false);
  });

  it("is light for --list, which runs nothing", () => {
    expect(isHeavyPlaywright(argv("--list"))).toBe(false);
  });
});

describe("lowerPriority", () => {
  it("does nothing when MC_TEST_PRIORITY=normal, and lowers the priority otherwise", () => {
    const normal = os.getPriority();
    expect(lowerPriority({ MC_TEST_PRIORITY: "normal" })).toBe(false);
    expect(os.getPriority()).toBe(normal);
    expect(lowerPriority({})).toBe(true);
    expect(os.getPriority()).toBeGreaterThan(os.constants.priority.PRIORITY_NORMAL);
  });
});

describe("takeSlot", () => {
  it("takes nothing when MC_TEST_QUEUE=0", () => {
    expect(takeSlot("x", { env: { MC_TEST_QUEUE: "0" } })).toBe(false);
  });
});

// --- 5.3 E4 fix 1: the Node runs name their cores ---------------------------------------------------------------------
describe("playwrightWorkers and playwrightCores (5.3 E4 fix 1)", () => {
  it("reads --workers and -j in both spellings, else the config's one worker", () => {
    expect(playwrightWorkers(argv())).toBe(CONFIG_WORKERS);
    expect(CONFIG_WORKERS).toBe(1);
    expect(playwrightWorkers(argv("--workers", "3"))).toBe(3);
    expect(playwrightWorkers(argv("--workers=2", "e2e/a.spec.ts"))).toBe(2);
    expect(playwrightWorkers(argv("-j", "4"))).toBe(4);
    expect(playwrightWorkers(argv("-j=5"))).toBe(5);
  });

  it("takes a percentage of the logical cores, rounded down as Playwright does, and falls back on anything unreadable", () => {
    expect(playwrightWorkers(argv("--workers=50%"), 1, 12)).toBe(6);
    expect(playwrightWorkers(argv("--workers", "10%"), 1, 12)).toBe(1); // 1.2 -> 1
    expect(playwrightWorkers(argv("--workers", "1%"), 1, 12)).toBe(1); // at least one
    expect(playwrightWorkers(argv("--workers", "0"))).toBe(CONFIG_WORKERS);
    expect(playwrightWorkers(argv("--workers", "lots"))).toBe(CONFIG_WORKERS);
    expect(playwrightWorkers(argv("--workers"))).toBe(CONFIG_WORKERS); // no value after it
  });

  it("never reads another flag's value as the workers (review 4)", () => {
    expect(playwrightWorkers(argv("--grep", "-j", "3"))).toBe(CONFIG_WORKERS); // "-j" is the grep text, 3 a file
    expect(playwrightWorkers(argv("-g", "--workers", "--workers", "2"))).toBe(2);
  });

  it("asks for the workers plus one core for the servers and the browser", () => {
    expect(SERVER_CORES).toBe(1);
    expect(playwrightCores(argv())).toBe(2);
    expect(playwrightCores(argv("--workers", "3"))).toBe(4);
  });
});

describe("queued.mjs arguments and the acquire command (5.3 E4 fix 1)", () => {
  it("reads an optional leading --cores, then the label and the command", () => {
    expect(parseQueuedArgs(["--cores", "4", "pnpm verify", "pnpm", "run", "x"])).toEqual({
      cores: 4,
      label: "pnpm verify",
      command: ["pnpm", "run", "x"],
    });
    expect(parseQueuedArgs(["label", "cmd"])).toEqual({ cores: undefined, label: "label", command: ["cmd"] });
    expect(() => parseQueuedArgs(["--cores", "0", "l", "c"])).toThrow(/whole number/);
    expect(() => parseQueuedArgs(["--cores", "four", "l", "c"])).toThrow(/whole number/);
  });

  it("passes --cores to the queue only when the run names them (none: the whole budget, as before)", () => {
    expect(acquireArgs("pnpm verify", 42, 4).slice(1)).toEqual([
      "acquire",
      "--owner-pid",
      "42",
      "--label",
      "pnpm verify",
      "--cores",
      "4",
    ]);
    expect(acquireArgs("playwright", 42, undefined)).not.toContain("--cores");
  });

  it("pnpm verify asks for VERIFY_CORES (about 4)", () => {
    const pkg = JSON.parse(readFileSync(path.join(here, "..", "package.json"), "utf8")) as {
      scripts: Record<string, string>;
    };
    expect(VERIFY_CORES).toBe(4);
    expect(pkg.scripts.verify).toBe(
      `node scripts/queued.mjs --cores ${String(VERIFY_CORES)} "pnpm verify" pnpm run verify:steps`,
    );
    // review 2: Vitest's coverage pool, the heaviest step, stays inside the booked cores (one left for the rest)
    expect(pkg.scripts["verify:steps"]).toContain(`pnpm coverage --maxWorkers=${String(VERIFY_CORES - 1)}`);
  });
});

describe("the real queue records the cores a Node run names (5.3 E4 fix 1)", () => {
  const queueEnv = (dir: string) => {
    const env: NodeJS.ProcessEnv = { ...process.env, MC_TEST_QUEUE_DIR: dir, MC_TEST_QUEUE_CORES: "8" };
    delete env.MC_TEST_QUEUE;
    delete env.MC_TEST_QUEUE_SLOT; // ENV_SLOT
    return env;
  };

  it("takeSlot holds just its cores in the queue's file", { timeout: 60_000 }, () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "mc-queue-"));
    const before = process.env[ENV_SLOT];
    try {
      expect(takeSlot("playwright", { env: queueEnv(dir), cores: 3 })).toBe(true);
      const state = JSON.parse(readFileSync(path.join(dir, "slot.json"), "utf8")) as {
        holders: { pid: number; cores: number; light: boolean }[];
      };
      expect(state.holders).toHaveLength(1);
      expect(state.holders[0]).toMatchObject({ pid: process.pid, cores: 3, light: false });
    } finally {
      if (before === undefined)
        delete process.env.MC_TEST_QUEUE_SLOT; // ENV_SLOT
      else process.env[ENV_SLOT] = before;
      // review 10: free it now, in the same folder, before the folder goes
      spawnSync(
        findPython().path,
        [path.join(repoRoot, "tools", "test_queue.py"), "release", "--owner-pid", String(process.pid)],
        {
          env: queueEnv(dir),
        },
      );
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it(
    "queued.mjs --cores N runs its command while holding N cores, and refuses a bad count",
    { timeout: 60_000 },
    () => {
      const dir = mkdtempSync(path.join(os.tmpdir(), "mc-queue-"));
      try {
        const show = `node -e "process.stdout.write(require('fs').readFileSync(process.argv[1],'utf8'))" "${path.join(dir, "slot.json")}"`;
        const done = spawnSync(
          process.execPath,
          [path.join(here, "queued.mjs"), "--cores", "3", "check", show],
          {
            env: queueEnv(dir),
            encoding: "utf8",
          },
        );
        expect(done.status, done.stderr).toBe(0);
        const state = JSON.parse(done.stdout) as { holders: { cores: number; label: string }[] };
        expect(state.holders.map((h) => [h.label, h.cores])).toEqual([["check", 3]]);
        const bad = spawnSync(
          process.execPath,
          [path.join(here, "queued.mjs"), "--cores", "x", "check", "node -v"],
          {
            env: queueEnv(dir),
            encoding: "utf8",
          },
        );
        expect(bad.status).toBe(2);
        expect(bad.stderr).toContain("--cores needs a whole number");
      } finally {
        rmSync(dir, { recursive: true, force: true });
      }
    },
  );
});
