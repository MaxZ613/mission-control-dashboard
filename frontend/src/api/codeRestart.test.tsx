/**
 * 5.2 CR (docs/briefs/s5-2-cr-report.md): after the collector restarts on newer rule code, the backend's health answer
 * says `server_code: "stale"` and the app restarts its sidecar and moves to it, so the Agents page shows the new rules'
 * rows without reopening the app. Synthetic answers only (MSW, the demo signer); the sidecar restart is a fake.
 */
import { render, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { AppDataProvider, createAppData } from "@/api/AppData";
import { apiBase } from "@/api/base";
import { createQueryClient } from "@/api/DataProvider";
import { CODE_RESTART_COOLDOWN_MS, codeRestarter, createCodeRestarter } from "@/api/rebase";
import { createStream } from "@/api/stream";
import { fetchAgentsAnswer, useSource } from "@/api/useSource";
import { AGENTS_BASE, healthBody, signedJson } from "@/test/agents";
import { takeConsoleCalls } from "@/test/console-guard";
import { FakeEventSource } from "@/test/fake-event-source";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";

const NEW = "http://127.0.0.1:50999";

vi.mock("@/api/backend", async (original) => ({
  ...(await original<typeof import("@/api/backend")>()),
  restartBackend: vi.fn(() => Promise.resolve("http://127.0.0.1:50999")),
}));

afterEach(() => {
  vi.clearAllMocks();
  codeRestarter.reset(); // the app's one restarter: no cool-down carried into the next test
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("createCodeRestarter", () => {
  it("restarts the sidecar and moves the app to its new URL", async () => {
    const restart = vi.fn(() => Promise.resolve(NEW));
    const rebase = vi.fn();
    expect(await createCodeRestarter().request({ restart, rebase })).toBe(true);
    expect(restart).toHaveBeenCalledTimes(1);
    expect(rebase).toHaveBeenCalledWith(NEW);
  });

  it("one restart at a time: a request while one runs does nothing", async () => {
    const pending = deferred<string>();
    const restart = vi.fn(() => pending.promise);
    const rebase = vi.fn();
    const restarter = createCodeRestarter();
    const first = restarter.request({ restart, rebase });
    expect(await restarter.request({ restart, rebase })).toBe(false);
    pending.resolve(NEW);
    expect(await first).toBe(true);
    expect(restart).toHaveBeenCalledTimes(1);
    expect(rebase).toHaveBeenCalledTimes(1);
  });

  it("at most one per cool-down, then again (a backend still stale never loops)", async () => {
    let now = 1_000_000;
    const restart = vi.fn(() => Promise.resolve(NEW));
    const rebase = vi.fn();
    const restarter = createCodeRestarter(() => now);
    expect(await restarter.request({ restart, rebase })).toBe(true);
    now += CODE_RESTART_COOLDOWN_MS - 1;
    expect(await restarter.request({ restart, rebase })).toBe(false);
    now += 1;
    expect(await restarter.request({ restart, rebase })).toBe(true);
    expect(restart).toHaveBeenCalledTimes(2);
  });

  it("reset forgets the cool-down", async () => {
    const restart = vi.fn(() => Promise.resolve(NEW));
    const restarter = createCodeRestarter(() => 42);
    await restarter.request({ restart, rebase: vi.fn() });
    expect(await restarter.request({ restart, rebase: vi.fn() })).toBe(false);
    restarter.reset();
    expect(await restarter.request({ restart, rebase: vi.fn() })).toBe(true);
  });

  it("a failed restart is swallowed, moves nothing and still counts for the cool-down", async () => {
    const now = 5_000_000;
    const restart = vi.fn(() => Promise.reject(new Error("backend exited during start")));
    const rebase = vi.fn();
    const restarter = createCodeRestarter(() => now);
    expect(await restarter.request({ restart, rebase })).toBe(false);
    expect(rebase).not.toHaveBeenCalled();
    expect(await restarter.request({ restart, rebase })).toBe(false);
    expect(restart).toHaveBeenCalledTimes(1);
  });

  it("a refused new URL (rebase throws) is swallowed too", async () => {
    const rebase = vi.fn(() => {
      throw new Error("Refused API base");
    });
    const restarter = createCodeRestarter();
    expect(
      await restarter.request({ restart: () => Promise.resolve("http://evil.example.com:1"), rebase }),
    ).toBe(false);
  });
});

describe("fetchAgentsAnswer: the health answer's server_code", () => {
  function deps() {
    const request = vi.fn(() => Promise.resolve(true));
    return { restarter: { request }, rebase: vi.fn(), restartBackend: vi.fn(() => Promise.resolve(NEW)) };
  }

  it("stale: asks the restarter once per answer, with the sidecar restart and the move", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) =>
        signedJson(request, { ...healthBody(), server_code: "stale" }),
      ),
    );
    const d = deps();
    const body = await fetchAgentsAnswer("agents-health", "off", undefined, d);
    expect((body as { server_code?: string }).server_code).toBe("stale");
    expect(d.restarter.request).toHaveBeenCalledTimes(1);
    expect(d.restarter.request).toHaveBeenCalledWith({ restart: d.restartBackend, rebase: d.rebase });
  });

  it.each([["current"], [undefined]])(
    "server_code %s: no restart (an older server sends none)",
    async (code) => {
      server.use(
        http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) =>
          signedJson(request, code === undefined ? healthBody() : { ...healthBody(), server_code: code }),
        ),
      );
      const d = deps();
      const body = await fetchAgentsAnswer("agents-health", "off", undefined, d);
      expect((body as { collector: string }).collector).toBe("running");
      expect(d.restarter.request).not.toHaveBeenCalled();
    },
  );

  it("an unknown server_code word is an unexpected answer (rejected), never a restart", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) =>
        signedJson(request, { ...healthBody(), server_code: "restart-now" }),
      ),
    );
    const d = deps();
    await expect(fetchAgentsAnswer("agents-health", "off", undefined, d)).rejects.toThrow();
    expect(d.restarter.request).not.toHaveBeenCalled();
    expect(takeConsoleCalls()).toEqual([
      "console.warn: Unexpected response from /api/agents/health: server_code: invalid_value",
    ]);
  });

  it("an unverified stale answer is refused before anything restarts", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) =>
        signedJson(request, { ...healthBody(), server_code: "stale" }, 200, "no-proof"),
      ),
    );
    const d = deps();
    await expect(fetchAgentsAnswer("agents-health", "off", undefined, d)).rejects.toThrow();
    expect(d.restarter.request).not.toHaveBeenCalled();
  });

  it("other keys are fetched as before and never look at server_code", async () => {
    const paths: string[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/usage`, ({ request }) => {
        paths.push(new URL(request.url).pathname);
        return signedJson(request, { server_code: "stale" });
      }),
    );
    const d = deps();
    await expect(fetchAgentsAnswer("agents-usage", "off", undefined, d)).rejects.toThrow();
    expect(paths).toEqual(["/api/agents/usage"]);
    expect(d.restarter.request).not.toHaveBeenCalled();
    expect(takeConsoleCalls()).toHaveLength(1); // the usage schema's own warning: the answer is not a usage body
  });
});

describe("useSource('agents-health') after a collector restart", () => {
  function Health() {
    const source = useSource("agents-health");
    return <p data-testid="health">{source.data?.collector ?? "-"}</p>;
  }

  it("the friction replay: current answers restart nothing; the first stale answer restarts the sidecar once and moves the app to it", async () => {
    const { restartBackend } = await import("@/api/backend");
    let code: "current" | "stale" = "current";
    let requests = 0;
    const moved: string[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => {
        requests += 1;
        return signedJson(request, { ...healthBody(), server_code: code });
      }),
      http.get(`${NEW}/api/agents/health`, ({ request }) => {
        moved.push(new URL(request.url).pathname);
        return signedJson(request, { ...healthBody(), server_code: "current" }); // the new sidecar: new code
      }),
    );
    const queryClient = createQueryClient();
    const data = createAppData(queryClient, (url) => createStream({ url, EventSource: FakeEventSource }));
    onTestFinished(() => {
      data.getStream().close();
    });
    render(
      <AppDataProvider data={data}>
        <Health />
      </AppDataProvider>,
    );
    expect(await screen.findByText("running")).toBeInTheDocument();
    await queryClient.refetchQueries({ queryKey: ["agents-health"] });
    expect(restartBackend).not.toHaveBeenCalled();
    const before = requests;
    code = "stale"; // the collector came back on newer code than this backend loaded
    await queryClient.refetchQueries({ queryKey: ["agents-health"] });
    await waitFor(() => {
      expect(apiBase()).toBe(NEW);
    });
    expect(restartBackend).toHaveBeenCalledTimes(1);
    expect(requests).toBe(before + 1); // the stale answer rode on the poll: no request of its own
    expect(FakeEventSource.latest.url).toBe(`${NEW}/api/stream`);
    await waitFor(() => {
      expect(moved).toContain("/api/agents/health"); // the move refetched the agents data from the new sidecar
    });
    await queryClient.refetchQueries({ queryKey: ["agents-health"] });
    expect(restartBackend).toHaveBeenCalledTimes(1); // current from the new sidecar, and the cool-down besides
  });

  it("a steady run of current answers makes no extra request and no restart", async () => {
    const { restartBackend } = await import("@/api/backend");
    let requests = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => {
        requests += 1;
        return signedJson(request, { ...healthBody(), server_code: "current" });
      }),
    );
    const { queryClient } = renderWithData(<Health />);
    expect(await screen.findByText("running")).toBeInTheDocument();
    for (let i = 0; i < 5; i += 1) await queryClient.refetchQueries({ queryKey: ["agents-health"] });
    expect(requests).toBe(6);
    expect(restartBackend).not.toHaveBeenCalled();
  });
});
