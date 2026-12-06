/**
 * A Playwright reporter that adds this run to the test-run record (brief wi-d; the format is in `./record.ts`). It sits
 * next to the list and html reporters and prints nothing, so `pnpm e2e` looks exactly as before.
 */
import { randomUUID } from "node:crypto";
import { relative } from "node:path";
import type { FullConfig, FullResult, Reporter, Suite, TestCase } from "@playwright/test/reporter";
import { RunRecorder, type EndFields } from "./record";

/** One test's final outcome, as the summary needs it (the reporter's tests build these by hand). */
export interface TestOutcome {
  /** `<spec file> > <describe> > <title>`. */
  id: string;
  outcome: ReturnType<TestCase["outcome"]>;
}

/** The counts and failing ids of a run (pure). A retried test that passed in the end (`flaky`) counts as passed and
 * is listed in `flakyIds`; a global timeout or an interrupt (Ctrl+C) is cut short. */
export function summarize(
  tests: readonly TestOutcome[],
  errors: number,
  status: FullResult["status"],
): EndFields {
  const fields = { passed: 0, failed: 0, errors, skipped: 0 };
  const failedIds: string[] = [];
  const flakyIds: string[] = [];
  for (const test of tests) {
    if (test.outcome === "flaky") flakyIds.push(test.id); // failed, then passed on a retry: the card's flaky chip
    if (test.outcome === "expected" || test.outcome === "flaky") fields.passed += 1;
    else if (test.outcome === "unexpected") {
      fields.failed += 1;
      failedIds.push(test.id);
    } else fields.skipped += 1;
  }
  return {
    ...fields,
    exit: status === "passed" ? 0 : 1,
    cutShort: status === "interrupted" || status === "timedout",
    failedIds,
    flakyIds,
  };
}

/** A test's id: its spec file relative to the test folder, then its describe titles and its own title. (`titlePath()`
 * is the root's "", the project's name, the file, then the describes and the title.) */
export function testId(test: Pick<TestCase, "titlePath" | "location">, testDir: string): string {
  const file = relative(testDir, test.location.file).replaceAll("\\", "/");
  return [file, ...test.titlePath().slice(3)].join(" > ");
}

export default class PlaywrightRecord implements Reporter {
  private recorder: RunRecorder | null = null;
  private suite: Suite | null = null;
  private testDir = process.cwd();
  private errors = 0;

  printsToStdio(): boolean {
    return false;
  }

  onBegin(config: FullConfig, suite: Suite): void {
    this.suite = suite;
    this.testDir = config.projects[0]?.testDir ?? config.rootDir;
    // process.env, never a constructor parameter: Playwright passes the reporter's options to the constructor
    this.recorder = new RunRecorder("playwright", config.rootDir, randomUUID(), process.env);
    this.recorder.begin();
  }

  onError(): void {
    this.errors += 1;
  }

  onEnd(result: FullResult): void {
    if (this.recorder === null || this.suite === null) return;
    try {
      const tests = this.suite
        .allTests()
        .map((test) => ({ id: testId(test, this.testDir), outcome: test.outcome() }));
      this.recorder.end(summarize(tests, this.errors, result.status));
    } catch {
      // the record never fails a run
    }
  }
}
