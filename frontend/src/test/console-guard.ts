import { afterEach, beforeEach } from "vitest";

/**
 * Plan §10: a console.error / console.warn during a test fails it (in afterEach). Add a named, commented allowance only
 * for a known library warning. The calls are recorded, not thrown: throwing inside console.error changes how React
 * behaves. The replacement is a direct assignment, so `vi.restoreAllMocks()` in a test cannot remove the guard.
 */
const calls: string[] = [];
const original = { error: console.error, warn: console.warn };

function format(args: unknown[]): string {
  return args
    .map((arg) =>
      typeof arg === "string"
        ? arg
        : arg instanceof Error
          ? `${arg.name}: ${arg.message}`
          : JSON.stringify(arg),
    )
    .join(" ");
}

/** Returns and clears what the guard has recorded; a test that deliberately triggers a console call must drain it. */
export function takeConsoleCalls(): string[] {
  return calls.splice(0, calls.length);
}

export function installConsoleGuard(): void {
  beforeEach(() => {
    calls.length = 0;
    for (const level of ["error", "warn"] as const) {
      console[level] = (...args: unknown[]) => {
        calls.push(`console.${level}: ${format(args)}`);
      };
    }
  });
  afterEach(() => {
    console.error = original.error;
    console.warn = original.warn;
    const leftover = takeConsoleCalls();
    if (leftover.length > 0)
      throw new Error(`Unexpected console output during the test:\n${leftover.join("\n")}`);
  });
}
