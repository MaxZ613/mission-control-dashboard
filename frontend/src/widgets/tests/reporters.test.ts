/**
 * wi-d: the frontend test-run reporters' pure parts (`test-reporters/`): the shared line builder, each reporter's
 * summary, and where the record goes (a temp repo with a worktree, read as files: no git runs).
 */
import { mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import PlaywrightRecord, {
  summarize as summarizePlaywright,
  testId,
} from "../../../test-reporters/playwright-record";
import {
  buildLine,
  cappedIds,
  enabled,
  endEntry,
  headCommit,
  linkedWorktree,
  MAX_LINE_BYTES,
  recordRoot,
  ROTATE_BYTES,
  RunRecorder,
  startEntry,
  utcIso,
} from "../../../test-reporters/record";
import VitestRecord, { summarize as summarizeVitest } from "../../../test-reporters/vitest-record";

const temps: string[] = [];
afterEach(() => {
  for (const folder of temps.splice(0)) rmSync(folder, { recursive: true, force: true });
});
const temp = (): string => {
  const folder = mkdtempSync(join(tmpdir(), "mc-record-"));
  temps.push(folder);
  return folder;
};

const SHA_MAIN = "a".repeat(40);
const SHA_SIDE = "b".repeat(40);

describe("the line builder (the pytest plugin's format)", () => {
  it("writes compact ASCII JSON lines with the plugin's field names", () => {
    const start = buildLine(startEntry("vitest", "run-1", "2026-11-22T10:00:00Z"));
    expect(start).toBe(
      '{"v":1,"suite":"vitest","run":"run-1","event":"start","started_at":"2026-11-22T10:00:00Z"}\n',
    );
    const fields = {
      passed: 3,
      failed: 1,
      errors: 0,
      skipped: 2,
      exit: 1,
      cutShort: false,
      failedIds: ["a > é"],
    };
    const end = JSON.parse(
      buildLine(endEntry("vitest", "run-1", "2026-11-22T10:00:00Z", 61.789, fields, null)) ?? "",
    ) as unknown;
    expect(end).toEqual({
      v: 1,
      suite: "vitest",
      run: "run-1",
      event: "end",
      started_at: "2026-11-22T10:00:00Z",
      duration_s: 61.79,
      passed: 3,
      failed: 1,
      errors: 0,
      skipped: 2,
      exit: 1,
      cut_short: false,
      commit: null,
      dirty: null, // no git runs in Node: unknown, so the reader leaves this run out of its cross-run flaky rule
      failed_ids: ["a > é"],
    });
    const withFlakes = JSON.parse(
      buildLine(
        endEntry("playwright", "run-2", "2026-11-22T10:00:00Z", 1, { ...fields, flakyIds: ["b > c"] }, null),
      ) ?? "",
    ) as Record<string, unknown>;
    expect(withFlakes["flaky_ids"]).toEqual(["b > c"]);
    expect(buildLine({ name: "é" })).toBe('{"name":"\\u00e9"}\n'); // ASCII only, as Python's ensure_ascii
    expect(utcIso(Date.UTC(2026, 10, 22, 10, 0, 0, 999))).toBe("2026-11-22T10:00:00Z");
  });

  it("keeps at most 50 failed ids of 300 characters and stays under 8 KB", () => {
    const ids = Array.from({ length: 80 }, (_, n) => `e2e/${String(n)}.spec.ts > ${"x".repeat(400)}`);
    const line = buildLine({ v: 1, failed_ids: ids }) ?? "";
    expect(line.length).toBeLessThanOrEqual(MAX_LINE_BYTES);
    const kept = (JSON.parse(line) as { failed_ids: string[] }).failed_ids;
    expect(kept.length).toBeGreaterThan(0);
    expect(kept).toEqual(ids.slice(0, kept.length).map((id) => id.slice(0, 300)));
    expect(cappedIds(["a", "a", "", ...Array.from({ length: 60 }, (_, n) => `n${String(n)}`)])).toHaveLength(
      50,
    );
    expect(buildLine({ pad: "x".repeat(MAX_LINE_BYTES) })).toBeNull();
    const both = buildLine({ v: 1, failed_ids: ids, flaky_ids: ids }) ?? "";
    expect(both.length).toBeLessThanOrEqual(MAX_LINE_BYTES);
    const kept2 = JSON.parse(both) as { failed_ids: string[]; flaky_ids: string[] };
    expect(kept2.flaky_ids.length).toBeLessThanOrEqual(50); // capped like failed_ids
  });
});

describe("the summaries", () => {
  it("Vitest: counts, failing ids as file > full name, a module error, an interrupt", () => {
    const modules = [
      {
        file: "src/a.test.ts",
        failedOutside: false,
        tests: [
          { name: "A works", state: "passed" as const },
          { name: "A breaks", state: "failed" as const },
          { name: "A later", state: "skipped" as const },
        ],
      },
      { file: "src/b.test.ts", failedOutside: true, tests: [] },
    ];
    expect(summarizeVitest(modules, 1, "failed")).toEqual({
      passed: 1,
      failed: 1,
      errors: 2,
      skipped: 1,
      exit: 1,
      cutShort: false,
      failedIds: ["src/a.test.ts > A breaks", "src/b.test.ts"],
    });
    expect(summarizeVitest([], 0, "interrupted")).toMatchObject({ exit: 1, cutShort: true });
    expect(summarizeVitest([], 0, "passed")).toMatchObject({ exit: 0, cutShort: false });
  });

  it("Playwright: a flaky retry passes, an unexpected one fails, a timeout or Ctrl+C is cut short", () => {
    const tests = [
      { id: "a.spec.ts > one", outcome: "expected" as const },
      { id: "a.spec.ts > two", outcome: "flaky" as const },
      { id: "a.spec.ts > three", outcome: "unexpected" as const },
      { id: "a.spec.ts > four", outcome: "skipped" as const },
    ];
    expect(summarizePlaywright(tests, 1, "failed")).toEqual({
      passed: 2,
      failed: 1,
      errors: 1,
      skipped: 1,
      exit: 1,
      cutShort: false,
      failedIds: ["a.spec.ts > three"],
      flakyIds: ["a.spec.ts > two"],
    });
    expect(summarizePlaywright([], 0, "interrupted").cutShort).toBe(true);
    expect(summarizePlaywright([], 0, "timedout").cutShort).toBe(true);
    const test = {
      titlePath: () => ["", "chromium", "tests-health.spec.ts", "card", "shows it"],
      location: { file: join("C:", "app", "e2e", "tests-health.spec.ts"), line: 1, column: 1 },
    };
    expect(testId(test, join("C:", "app", "e2e"))).toBe("tests-health.spec.ts > card > shows it");
  });
});

/** A main checkout with `.git` and a worktree whose `.git` file points into `.git/worktrees/side`, as git lays them out. */
function repoWithWorktree(): { main: string; side: string } {
  const root = temp();
  const main = join(root, "main");
  const side = join(root, "side");
  mkdirSync(join(main, ".git", "refs", "heads"), { recursive: true });
  mkdirSync(join(main, ".git", "worktrees", "side"), { recursive: true });
  mkdirSync(join(side, "frontend"), { recursive: true });
  writeFileSync(join(main, ".git", "HEAD"), "ref: refs/heads/main\n");
  writeFileSync(join(main, ".git", "refs", "heads", "main"), `${SHA_MAIN}\n`);
  writeFileSync(join(main, ".git", "packed-refs"), `# pack-refs with: peeled\n${SHA_SIDE} refs/heads/side\n`);
  writeFileSync(join(main, ".git", "worktrees", "side", "HEAD"), "ref: refs/heads/side\n");
  writeFileSync(join(main, ".git", "worktrees", "side", "commondir"), "../..\n");
  writeFileSync(join(side, ".git"), `gitdir: ${join(main, ".git", "worktrees", "side")}\n`);
  writeFileSync(join(side, "frontend", "package.json"), "{}\n");
  return { main, side };
}

/** RD: switched on explicitly, so a worktree's run records (the default there is off). */
const ON = { MC_TEST_RECORD: "1" } as const;

describe("where the record goes", () => {
  it("a worktree's runs go to the main checkout, with the worktree's own commit", () => {
    const { main, side } = repoWithWorktree();
    expect(recordRoot(join(side, "frontend"))).toBe(main);
    expect(headCommit(join(side, "frontend"))).toBe(SHA_SIDE); // from packed-refs
    expect(headCommit(main)).toBe(SHA_MAIN);
    const plain = temp();
    mkdirSync(join(plain, "app", "deep"), { recursive: true });
    writeFileSync(join(plain, "app", "package.json"), "{}\n");
    expect(recordRoot(join(plain, "app", "deep"))).toBe(join(plain, "app")); // no git: the nearest package.json
    expect(headCommit(join(plain, "app"))).toBeNull();
  });

  it("writes a start and an end line, rotates past 1 MB, and is off with MC_TEST_RECORD=0", () => {
    const { main, side } = repoWithWorktree();
    const record = join(main, ".mc", "test-runs.jsonl");
    mkdirSync(join(main, ".mc"));
    writeFileSync(record, "x".repeat(ROTATE_BYTES));
    let now = Date.UTC(2026, 10, 22, 10, 0, 0);
    const recorder = new RunRecorder("vitest", side, "run-1", ON, () => now); // RD: switched on in a worktree
    recorder.begin();
    now += 2500;
    recorder.end({ passed: 1, failed: 0, errors: 0, skipped: 0, exit: 0, cutShort: false, failedIds: [] });
    const lines = readFileSync(record, "utf8")
      .trim()
      .split("\n")
      .map((line) => JSON.parse(line) as Record<string, unknown>);
    expect(lines.map((line) => line["event"])).toEqual(["start", "end"]);
    expect(lines[1]).toMatchObject({ duration_s: 2.5, commit: SHA_SIDE, run: "run-1" });
    expect(readFileSync(join(main, ".mc", "test-runs.1.jsonl"), "utf8")).toHaveLength(ROTATE_BYTES);
    const off = new RunRecorder("vitest", side, "run-2", { MC_TEST_RECORD: "0" });
    off.begin();
    off.end({ passed: 1, failed: 0, errors: 0, skipped: 0, exit: 0, cutShort: false, failedIds: [] });
    expect(readFileSync(record, "utf8").trim().split("\n")).toHaveLength(2);
  });

  it("never rotates over a rotation a moment old, and a failed rotation still appends the line", () => {
    const { main, side } = repoWithWorktree();
    const folder = join(main, ".mc");
    const record = join(folder, "test-runs.jsonl");
    const rotated = join(folder, "test-runs.1.jsonl");
    mkdirSync(folder);
    const full = "x".repeat(ROTATE_BYTES);
    writeFileSync(record, full);
    writeFileSync(rotated, "just rotated by another run\n"); // written now
    const line = () => ({
      passed: 1,
      failed: 0,
      errors: 0,
      skipped: 0,
      exit: 0,
      cutShort: false,
      failedIds: [],
    });
    const first = new RunRecorder("vitest", side, "run-a", ON);
    first.begin();
    expect(readFileSync(rotated, "utf8")).toBe("just rotated by another run\n"); // left alone
    expect(readFileSync(record, "utf8").startsWith(full)).toBe(true);
    first.end(line());
    rmSync(rotated);
    mkdirSync(join(rotated, "blocked"), { recursive: true }); // a folder in the way: the rename fails
    const old = new Date(Date.now() - 3_600_000);
    utimesSync(rotated, old, old);
    const second = new RunRecorder("vitest", side, "run-b", ON);
    second.begin();
    const lines = readFileSync(record, "utf8").slice(full.length).trim().split("\n");
    expect(lines.map((text) => (JSON.parse(text) as { run: string }).run)).toEqual([
      "run-a",
      "run-a",
      "run-b",
    ]);
    rmSync(rotated, { recursive: true });
    writeFileSync(rotated, "old\n");
    utimesSync(rotated, old, old);
    second.end(line()); // an old rotated file is rotated over, and marked as just rotated
    expect(readFileSync(rotated, "utf8").startsWith(full)).toBe(true);
    expect(Date.now() - statSync(rotated).mtimeMs).toBeLessThan(60_000);
    expect(readFileSync(record, "utf8").trim().split("\n")).toHaveLength(1);
  });

  it("the reporters as the runners build them (options to the constructor) honour MC_TEST_RECORD=0 from the environment", () => {
    const root = temp();
    writeFileSync(join(root, "package.json"), "{}\n");
    const run = (off: boolean) => {
      if (off) vi.stubEnv("MC_TEST_RECORD", "0");
      else vi.stubEnv("MC_TEST_RECORD", "");
      const vitest = new (VitestRecord as unknown as new (options: object) => VitestRecord)({
        some: "option",
      });
      vitest.onInit({ config: { root, watch: false } } as unknown as Parameters<VitestRecord["onInit"]>[0]);
      vitest.onTestRunStart();
      vitest.onTestRunEnd([], [], "passed");
      const playwright = new (PlaywrightRecord as unknown as new (options: object) => PlaywrightRecord)({
        x: 1,
      });
      const suite = { allTests: () => [] } as unknown as Parameters<PlaywrightRecord["onBegin"]>[1];
      playwright.onBegin(
        { rootDir: root, projects: [] } as unknown as Parameters<PlaywrightRecord["onBegin"]>[0],
        suite,
      );
      playwright.onEnd({ status: "interrupted" } as Parameters<PlaywrightRecord["onEnd"]>[0]);
      vi.unstubAllEnvs();
    };
    run(true);
    expect(() => readFileSync(join(root, ".mc", "test-runs.jsonl"))).toThrow();
    run(false);
    const lines = readFileSync(join(root, ".mc", "test-runs.jsonl"), "utf8")
      .trim()
      .split("\n")
      .map((line) => JSON.parse(line) as Record<string, unknown>);
    expect(lines.map((line) => `${String(line["suite"])}/${String(line["event"])}`)).toEqual([
      "vitest/start",
      "vitest/end",
      "playwright/start",
      "playwright/end",
    ]);
    expect(lines[3]).toMatchObject({ cut_short: true, exit: 1 });
  });

  it("RD: the reporters as the runners build them record nothing from a worktree with the switch unset, and do with =1", () => {
    const { main, side } = repoWithWorktree();
    const record = join(main, ".mc", "test-runs.jsonl");
    const run = (value: string | undefined) => {
      vi.stubEnv("MC_TEST_RECORD", value);
      const vitest = new (VitestRecord as unknown as new (options: object) => VitestRecord)({});
      vitest.onInit({ config: { root: join(side, "frontend"), watch: false } } as unknown as Parameters<
        VitestRecord["onInit"]
      >[0]);
      vitest.onTestRunStart();
      vitest.onTestRunEnd([], [], "passed");
      const playwright = new (PlaywrightRecord as unknown as new (options: object) => PlaywrightRecord)({});
      playwright.onBegin(
        { rootDir: join(side, "frontend"), projects: [] } as unknown as Parameters<
          PlaywrightRecord["onBegin"]
        >[0],
        { allTests: () => [] } as unknown as Parameters<PlaywrightRecord["onBegin"]>[1],
      );
      playwright.onEnd({ status: "passed" } as Parameters<PlaywrightRecord["onEnd"]>[0]);
      vi.unstubAllEnvs();
    };
    run(undefined);
    run("");
    expect(() => readFileSync(record)).toThrow(); // nothing, and never inside the worktree either
    expect(() => readFileSync(join(side, ".mc", "test-runs.jsonl"))).toThrow();
    expect(() => readFileSync(join(side, "frontend", ".mc", "test-runs.jsonl"))).toThrow();
    run("1");
    const lines = readFileSync(record, "utf8").trim().split("\n");
    expect(lines.map((line) => (JSON.parse(line) as { suite: string }).suite)).toEqual([
      "vitest",
      "vitest",
      "playwright",
      "playwright",
    ]);
  });

  it("an unwritable record never throws and warns once, without a path", () => {
    const { main, side } = repoWithWorktree();
    writeFileSync(join(main, ".mc"), "a file where the folder should be");
    const lines: string[] = [];
    const spy = vi.spyOn(process.stderr, "write").mockImplementation((chunk: string | Uint8Array) => {
      lines.push(String(chunk));
      return true;
    });
    try {
      const recorder = new RunRecorder("playwright", side, "run-3", ON);
      recorder.begin();
      recorder.end({ passed: 0, failed: 0, errors: 0, skipped: 0, exit: 0, cutShort: false, failedIds: [] });
    } finally {
      spy.mockRestore();
    }
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatch(/^test record: not written \([A-Z]+\)\n$/);
  });
});

/** A folder under a `.git` FILE with no gitdir line: the git files cannot be read, so the switch cannot ask them. */
function unreadableGit(): string {
  const root = temp();
  mkdirSync(join(root, "proj"), { recursive: true });
  writeFileSync(join(root, ".git"), "not a pointer\n");
  writeFileSync(join(root, "proj", "package.json"), "{}\n");
  return join(root, "proj");
}

describe("RD: the switch (on in the main checkout, off in a linked worktree, MC_TEST_RECORD=1 or 0 wins)", () => {
  const where = () => {
    const { main, side } = repoWithWorktree();
    mkdirSync(join(main, "frontend"), { recursive: true });
    writeFileSync(join(main, "frontend", "package.json"), "{}\n");
    return {
      main: join(main, "frontend"),
      worktree: join(side, "frontend"),
      noGit: unreadableGit(),
      mainRoot: main,
    };
  };

  it("tells a linked worktree from the main checkout, and says null when it cannot read git", () => {
    const { main, worktree, noGit } = where();
    expect(linkedWorktree(main)).toBe(false);
    expect(linkedWorktree(worktree)).toBe(true);
    expect(linkedWorktree(noGit)).toBeNull();
    const plain = temp(); // no .git anywhere above a temp folder
    expect(linkedWorktree(plain)).toBeNull();
  });

  it.each([
    // value, main checkout, linked worktree, git cannot answer
    ["1", true, true, true],
    ["0", false, false, false],
    [undefined, true, false, true],
    ["", true, false, true],
    ["yes", true, false, true],
    ["true", true, false, true],
  ] as const)("MC_TEST_RECORD=%s: main %s, worktree %s, no git %s", (value, inMain, inWorktree, noGitOn) => {
    const { main, worktree, noGit } = where();
    const env = value === undefined ? {} : { MC_TEST_RECORD: value };
    expect(enabled(env, main)).toBe(inMain);
    expect(enabled(env, worktree)).toBe(inWorktree);
    expect(enabled(env, noGit)).toBe(noGitOn);
    expect(new RunRecorder("vitest", main, "r", env).on).toBe(inMain);
    expect(new RunRecorder("vitest", worktree, "r", env).on).toBe(inWorktree);
    expect(new RunRecorder("vitest", noGit, "r", env).on).toBe(noGitOn);
  });

  it.each([
    [undefined, ["main"]],
    ["1", ["main", "worktree"]],
    ["0", []],
  ] as const)("MC_TEST_RECORD=%s: the runs that land in the main checkout's record", (value, expected) => {
    const { main, worktree, mainRoot } = where();
    const env = value === undefined ? {} : { MC_TEST_RECORD: value };
    for (const [name, start] of [
      ["main", main],
      ["worktree", worktree],
    ] as const) {
      const recorder = new RunRecorder("vitest", start, name, env);
      recorder.begin();
      recorder.end({ passed: 1, failed: 0, errors: 0, skipped: 0, exit: 0, cutShort: false, failedIds: [] });
    }
    const record = join(mainRoot, ".mc", "test-runs.jsonl");
    if (expected.length === 0) {
      expect(() => readFileSync(record)).toThrow();
    } else {
      const lines = readFileSync(record, "utf8").trim().split("\n");
      expect(lines).toHaveLength(2 * expected.length);
      expect([...new Set(lines.map((line) => (JSON.parse(line) as { run: string }).run))]).toEqual(expected);
    }
    expect(() => readFileSync(join(worktree, ".mc", "test-runs.jsonl"))).toThrow(); // never inside the worktree
  });

  it("is read once, when the recorder is built", () => {
    const { worktree, mainRoot } = where();
    const env: NodeJS.ProcessEnv = { MC_TEST_RECORD: "1" };
    const recorder = new RunRecorder("vitest", worktree, "once", env);
    env["MC_TEST_RECORD"] = "0";
    recorder.begin();
    recorder.end({ passed: 1, failed: 0, errors: 0, skipped: 0, exit: 0, cutShort: false, failedIds: [] });
    expect(
      readFileSync(join(mainRoot, ".mc", "test-runs.jsonl"), "utf8")
        .trim()
        .split("\n"),
    ).toHaveLength(2);
  });
});
