/**
 * A Vitest reporter that adds this run to the test-run record (brief wi-d; the format is in `./record.ts`). It sits
 * next to the default reporter and prints nothing, so `pnpm test` / `pnpm verify` look exactly as before. Watch mode
 * reruns are not recorded (they run a few files at a time); `vitest run` is.
 */
import { randomUUID } from "node:crypto";
import { relative } from "node:path";
import type { Reporter, TestModule, TestRunEndReason, Vitest } from "vitest/node";
import { RunRecorder, type EndFields } from "./record";

/** What one test module contributes, as the summary needs it (the reporter's tests build these by hand). */
export interface ModuleOutcome {
  /** The module's path relative to the project root, with forward slashes. */
  file: string;
  /** The module failed outside any test (an import error, a failing hook at the top level). */
  failedOutside: boolean;
  tests: readonly { name: string; state: "passed" | "failed" | "skipped" | "pending" }[];
}

/** The counts and failing ids of a run (pure). A test id is `<file> > <full name>`. */
export function summarize(
  modules: readonly ModuleOutcome[],
  unhandledErrors: number,
  reason: TestRunEndReason,
): EndFields {
  const fields = { passed: 0, failed: 0, errors: unhandledErrors, skipped: 0 };
  const failedIds: string[] = [];
  for (const module of modules) {
    if (module.failedOutside) {
      fields.errors += 1;
      failedIds.push(module.file);
    }
    for (const test of module.tests) {
      if (test.state === "passed") fields.passed += 1;
      else if (test.state === "failed") {
        fields.failed += 1;
        failedIds.push(`${module.file} > ${test.name}`);
      } else fields.skipped += 1;
    }
  }
  return { ...fields, exit: reason === "passed" ? 0 : 1, cutShort: reason === "interrupted", failedIds };
}

function outcome(module: TestModule, root: string): ModuleOutcome {
  const tests = [...module.children.allTests()].map((test) => ({
    name: test.fullName,
    state: test.result().state,
  }));
  return {
    file: relative(root, module.moduleId).replaceAll("\\", "/"),
    failedOutside: module.state() === "failed" && module.errors().length > 0,
    tests,
  };
}

export default class VitestRecord implements Reporter {
  private recorder: RunRecorder | null = null;
  private root = process.cwd();

  onInit(vitest: Vitest): void {
    this.root = vitest.config.root;
    // process.env, never a constructor parameter: Vitest passes the reporter's options to the constructor
    if (!vitest.config.watch) this.recorder = new RunRecorder("vitest", this.root, randomUUID(), process.env);
  }

  onTestRunStart(): void {
    this.recorder?.begin();
  }

  onTestRunEnd(
    testModules: readonly TestModule[],
    unhandledErrors: readonly unknown[],
    reason: TestRunEndReason,
  ): void {
    if (this.recorder === null) return;
    try {
      this.recorder.end(
        summarize(
          testModules.map((module) => outcome(module, this.root)),
          unhandledErrors.length,
          reason,
        ),
      );
    } catch {
      // the record never fails a run
    }
  }
}
