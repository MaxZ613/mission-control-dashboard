import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterAll, afterEach, beforeAll, beforeEach } from "vitest";
import { resetApiBase, setApiBase } from "@/api/base";
import { resetReported } from "@/api/client";
import { installConsoleGuard } from "./console-guard";
import { FakeEventSource } from "./fake-event-source";
import { server } from "./server";

installConsoleGuard();

// (A8) waitFor / findBy* wait up to 3 s, not the library's 1 s: on a loaded machine (the mutation runs, the e2e suite at
// the same time) a first fetch through MSW and the signed-answer check can take over a second, and A4's alert-toast tests
// timed out there while passing alone. A passing test never waits longer; only a slow one gets the room.
configure({ asyncUtilTimeout: 3000 });

// Radix measures its trigger with ResizeObserver, which jsdom lacks; one stub for every test (F4 carry-over).
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe(): void {
      return undefined;
    }
    unobserve(): void {
      return undefined;
    }
    disconnect(): void {
      return undefined;
    }
  };
}

/** The base every test sees unless it sets another or calls `resetApiBase()`. */
export const TEST_API_BASE = "http://127.0.0.1:8000";

beforeAll(() => {
  server.listen({ onUnhandledFrame: "error" });
});
beforeEach(() => {
  setApiBase(TEST_API_BASE);
  FakeEventSource.reset();
});
afterEach(() => {
  cleanup();
  server.resetHandlers();
  resetApiBase();
  resetReported();
});
afterAll(() => {
  server.close();
});
