import { act, screen, waitFor } from "@testing-library/react";
import { http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useSource } from "@/api/useSource";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, attentionBody, attentionItem, healthBody, signedJson } from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";

afterEach(() => {
  useSettings.setState({ ...DEFAULT_SETTINGS });
  vi.unstubAllGlobals();
});

function Attention() {
  const source = useSource("agents-attention");
  return (
    <p data-testid="attention">
      {source.status}|{String(source.stale)}|{source.error ?? "-"}|{source.data?.count ?? "-"}|
      {source.fetchedAt ?? "-"}
    </p>
  );
}

describe("useSource: agents keys (signed queries)", () => {
  it("fetches with the privacy level in the signed path, and a level change is a new query at the new level", async () => {
    const paths: string[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => {
        const url = new URL(request.url);
        paths.push(`${url.pathname}${url.search}`);
        const level = url.searchParams.get("privacy");
        return signedJson(request, attentionBody(level === "off" ? [attentionItem()] : []));
      }),
    );
    useSettings.setState({ privacy: "off" });
    renderWithData(<Attention />);
    await waitFor(() => {
      expect(screen.getByTestId("attention").textContent).toMatch(
        /^ok\|false\|-\|1\|2026-11-16T12:00:00\+00:00/,
      );
    });
    act(() => {
      useSettings.setState({ privacy: "full" });
    });
    // never the previous level's data: it is loading, then the full-level answer
    await waitFor(() => {
      expect(screen.getByTestId("attention").textContent).toMatch(/^ok\|false\|-\|0\|/);
    });
    expect(paths).toEqual(["/api/agents/attention?privacy=off", "/api/agents/attention?privacy=full"]);
  });

  it("an unverified answer is unavailable with the reason 'unverified answer'", async () => {
    server.use(http.get(`${AGENTS_BASE}/api/agents/attention`, () => new Response("{}", { status: 200 })));
    renderWithData(<Attention />);
    await waitFor(
      () => {
        expect(screen.getByTestId("attention").textContent).toMatch(
          /^unavailable\|false\|unverified answer\|-/,
        );
      },
      { timeout: 5000 },
    );
  });

  it("the health key has no privacy query", async () => {
    const paths: string[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => {
        const url = new URL(request.url);
        paths.push(`${url.pathname}${url.search}`);
        return signedJson(request, healthBody());
      }),
    );
    function Health() {
      const source = useSource("agents-health");
      return <p data-testid="health">{source.data?.collector ?? "-"}</p>;
    }
    renderWithData(<Health />);
    expect(await screen.findByText("running")).toBeInTheDocument();
    expect(paths).toEqual(["/api/agents/health"]);
  });

  it("one notices connection per app however many agents sources are mounted; a notice refetches them", async () => {
    const made: { url: string; listeners: Map<string, () => void>; closed: boolean }[] = [];
    class Notices {
      listeners = new Map<string, () => void>();
      closed = false;
      constructor(readonly url: string) {
        made.push(this);
      }
      addEventListener(type: string, listener: () => void) {
        this.listeners.set(type, listener);
      }
      close() {
        this.closed = true;
      }
    }
    vi.stubGlobal("EventSource", Notices);
    let asked = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => {
        asked += 1;
        return signedJson(request, attentionBody());
      }),
    );
    const { unmount } = renderWithData(
      <>
        <Attention />
        <Attention />
      </>,
    );
    await waitFor(() => {
      expect(made).toHaveLength(1);
    });
    expect(made[0]?.url).toBe(`${AGENTS_BASE}/api/agents/stream?ticket=${"a".repeat(32)}`);
    await waitFor(() => {
      expect(asked).toBe(1); // the two share one query
    });
    act(() => {
      made[0]?.listeners.get("agents")?.();
    });
    await waitFor(() => {
      expect(asked).toBe(2);
    });
    unmount();
    expect(made[0]?.closed).toBe(true);
  });

  it("S4-perf: a notice refetches attention but not health (health keeps its own poll)", async () => {
    const made: { listeners: Map<string, () => void> }[] = [];
    class Notices {
      listeners = new Map<string, () => void>();
      constructor() {
        made.push(this);
      }
      addEventListener(type: string, listener: () => void) {
        this.listeners.set(type, listener);
      }
      close() {
        return undefined;
      }
    }
    vi.stubGlobal("EventSource", Notices);
    const asked = { attention: 0, health: 0 };
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => {
        asked.attention += 1;
        return signedJson(request, attentionBody());
      }),
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => {
        asked.health += 1;
        return signedJson(request, healthBody());
      }),
    );
    function Health() {
      const source = useSource("agents-health");
      return <p data-testid="health">{source.data?.collector ?? "-"}</p>;
    }
    renderWithData(
      <>
        <Attention />
        <Health />
      </>,
    );
    await waitFor(() => {
      expect(asked).toEqual({ attention: 1, health: 1 });
      expect(made).toHaveLength(1);
    });
    act(() => {
      made[0]?.listeners.get("agents")?.();
    });
    await waitFor(() => {
      expect(asked.attention).toBe(2);
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(asked.health).toBe(1);
  });

  it("HC-lag: notices during a running fetch never abort it; one more fetch follows when it ends", async () => {
    const made: { listeners: Map<string, () => void> }[] = [];
    class Notices {
      listeners = new Map<string, () => void>();
      constructor() {
        made.push(this);
      }
      addEventListener(type: string, listener: () => void) {
        this.listeners.set(type, listener);
      }
      close() {
        return undefined;
      }
    }
    vi.stubGlobal("EventSource", Notices);
    let asked = 0;
    let aborted = 0;
    let release: () => void = () => undefined;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/attention`, async ({ request }) => {
        asked += 1;
        if (asked === 2) {
          request.signal.addEventListener("abort", () => (aborted += 1));
          await new Promise<void>((resolve) => (release = resolve)); // the slow answer
        }
        return signedJson(request, attentionBody());
      }),
    );
    renderWithData(<Attention />);
    await waitFor(() => {
      expect(asked).toBe(1);
      expect(made).toHaveLength(1);
    });
    act(() => {
      made[0]?.listeners.get("agents")?.();
    });
    await waitFor(() => {
      expect(asked).toBe(2);
    });
    act(() => {
      made[0]?.listeners.get("agents")?.();
      made[0]?.listeners.get("agents")?.();
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(asked).toBe(2); // held behind the running fetch, not a new one each
    release();
    await waitFor(() => {
      expect(asked).toBe(3);
    });
    expect(aborted).toBe(0);
  });
});
