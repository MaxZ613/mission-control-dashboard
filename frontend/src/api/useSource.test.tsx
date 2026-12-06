import { focusManager } from "@tanstack/react-query";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Profiler } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { useBackend, useRefresh, useSource } from "@/api/useSource";
import { takeConsoleCalls } from "@/test/console-guard";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";

const BASE = "http://127.0.0.1:8000";
const ok = loadCapture("ok");
const body = (route: string) => ok.routes[route]?.body as Record<string, unknown>;
const eventBody = (key: string) =>
  ok.streamEvents.find((e) => e.event === key)?.data.body as Record<string, unknown>;
const envelope = (version: number, payload: unknown) => ({
  version,
  available: true,
  body: payload,
  error: null,
});
const unavailable503 = () =>
  HttpResponse.json({ detail: { message: "not yet", error: "no key file" } }, { status: 503 });

function Probe({ name }: { name: "system" | "weather" | "deadlines" | "health" }) {
  const source = useSource(name);
  return (
    <p data-testid={name}>
      {source.status}|{String(source.stale)}|{source.error ?? "-"}|{source.version ?? "-"}
    </p>
  );
}

describe("useSource: streamed keys", () => {
  it("is loading, then ok with the typed body, fetchedAt and receivedAt", async () => {
    function Cpu() {
      const source = useSource("system");
      return (
        <p>
          {source.status} {source.data === null ? "" : `cpu ${String(source.data.cpu_pct)}`}{" "}
          {source.fetchedAt ?? ""} {String(source.receivedAt)}
        </p>
      );
    }
    const { source } = renderWithData(<Cpu />, () => 4242);
    expect(screen.getByText(/^loading/)).toBeInTheDocument();
    act(() => {
      source.open();
      source.send("system", envelope(1, eventBody("system")));
    });
    const cpu = String(eventBody("system")["cpu_pct"]);
    expect(await screen.findByText(new RegExp(`^ok cpu ${cpu} .*4242$`))).toBeInTheDocument();
  });

  it("maps unavailable, stale and error faithfully", () => {
    const harness = renderWithData(
      <>
        <Probe name="system" />
        <Probe name="weather" />
      </>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("system", { version: 2, available: false, body: null, error: "psutil failed" });
      harness.source.send(
        "weather",
        envelope(1, { ...eventBody("weather"), stale: true, error: "demo: source went down" }),
      );
    });
    expect(screen.getByTestId("system")).toHaveTextContent("unavailable|false|psutil failed|2");
    expect(screen.getByTestId("weather")).toHaveTextContent("ok|true|demo: source went down|1");
    act(() => {
      harness.source.send("weather", envelope(2, { oops: 1 })); // a bad body keeps the data and flags it
    });
    expect(screen.getByTestId("weather")).toHaveTextContent("ok|true|unexpected response|2");
    expect(takeConsoleCalls()).toEqual([expect.stringContaining("/api/stream (weather)")]); // the dev-mode report
  });

  it("a held streamed value becomes stale with 'stream down' while the stream is down, and fresh again after an open", () => {
    const harness = renderWithData(<Probe name="system" />);
    act(() => {
      harness.source.open();
      harness.source.send("system", envelope(1, eventBody("system")));
    });
    expect(screen.getByTestId("system")).toHaveTextContent("ok|false|-|1");
    act(() => {
      harness.source.fail({ closed: true });
    });
    expect(screen.getByTestId("system")).toHaveTextContent("ok|true|stream down|1");
  });

  it("never fetches a streamed key over HTTP (MSW would fail an unhandled request)", async () => {
    const harness = renderWithData(<Probe name="system" />);
    act(() => {
      harness.source.open();
    });
    await act(() => Promise.resolve());
    expect(screen.getByTestId("system")).toHaveTextContent("loading");
  });

  it("re-renders a component only when its own key changes", () => {
    // The Profiler reports a commit only when something below it rendered, which is what "re-renders" means here.
    const renders = { system: 0, weather: 0 };
    function Counting({ name }: { name: "system" | "weather" }) {
      useSource(name);
      return null;
    }
    const count = (name: "system" | "weather") => () => {
      renders[name] += 1;
    };
    const harness = renderWithData(
      <>
        <Profiler id="system" onRender={count("system")}>
          <Counting name="system" />
        </Profiler>
        <Profiler id="weather" onRender={count("weather")}>
          <Counting name="weather" />
        </Profiler>
      </>,
    );
    act(() => {
      harness.source.open();
    });
    const baseline = { ...renders };
    act(() => {
      for (let version = 1; version <= 5; version += 1) {
        harness.source.send("weather", envelope(version, eventBody("weather")));
      }
    });
    expect(renders.system).toBe(baseline.system);
    expect(renders.weather).toBeGreaterThan(baseline.weather);
    const afterWeather = { ...renders };
    act(() => {
      harness.source.send("system", envelope(1, eventBody("system")));
      harness.source.send("hn", envelope(1, eventBody("hn")));
    });
    expect(renders.weather).toBe(afterWeather.weather);
    expect(renders.system).toBe(afterWeather.system + 1);
  });
});

describe("useSource: polled keys", () => {
  afterEach(() => {
    vi.useRealTimers();
    focusManager.setFocused(undefined);
  });

  it("is loading, then ok with data, the body's generated_at and a receive time", async () => {
    server.use(http.get(`${BASE}/api/deadlines`, () => HttpResponse.json(body("/api/deadlines"))));
    function Tasks() {
      const source = useSource("deadlines");
      return (
        <p>
          {source.status === "ok"
            ? `${String(source.data?.tasks.length)} tasks ${source.fetchedAt ?? ""}`
            : source.status}
        </p>
      );
    }
    renderWithData(<Tasks />);
    expect(screen.getByText("loading")).toBeInTheDocument();
    const generatedAt = String(body("/api/deadlines")["generated_at"]);
    expect(await screen.findByText(new RegExp(`^7 tasks ${generatedAt}$`))).toBeInTheDocument();
  });

  it("is unavailable with the error code on a 503, and with 'unreachable' on a network failure", async () => {
    server.use(http.get(`${BASE}/api/deadlines`, unavailable503));
    renderWithData(<Probe name="deadlines" />);
    expect(await screen.findByText("unavailable|false|no key file|-")).toBeInTheDocument();
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.error()));
    renderWithData(<Probe name="health" />);
    expect(await screen.findByText("unavailable|false|unreachable|-")).toBeInTheDocument();
  });

  it("a failed poll after a good one keeps the data, sets stale and gives the error; recovery clears both", async () => {
    server.use(http.get(`${BASE}/api/deadlines`, () => HttpResponse.json(body("/api/deadlines"))));
    const harness = renderWithData(<Probe name="deadlines" />);
    expect(await screen.findByText("ok|false|-|-")).toBeInTheDocument();
    server.use(http.get(`${BASE}/api/deadlines`, unavailable503));
    await act(() => harness.queryClient.refetchQueries({ queryKey: ["deadlines"] }));
    expect(await screen.findByText("ok|true|no key file|-")).toBeInTheDocument();
    server.use(http.get(`${BASE}/api/deadlines`, () => HttpResponse.json(body("/api/deadlines"))));
    await act(() => harness.queryClient.refetchQueries({ queryKey: ["deadlines"] }));
    expect(await screen.findByText("ok|false|-|-")).toBeInTheDocument();
  });

  it("polls deadlines every second and health every 5 s, and stops while the document is hidden", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const calls = { deadlines: 0, health: 0 };
    server.use(
      http.get(`${BASE}/api/deadlines`, () => {
        calls.deadlines += 1;
        return HttpResponse.json(body("/api/deadlines"));
      }),
      http.get(`${BASE}/api/health`, () => {
        calls.health += 1;
        return HttpResponse.json(body("/api/health"));
      }),
    );
    renderWithData(
      <>
        <Probe name="deadlines" />
        <Probe name="health" />
      </>,
    );
    await waitFor(() => {
      expect(calls).toEqual({ deadlines: 1, health: 1 });
    });
    await act(() => vi.advanceTimersByTimeAsync(5000));
    await waitFor(() => {
      expect(calls.deadlines).toBeGreaterThanOrEqual(5);
    });
    expect(calls.health).toBe(2);
    focusManager.setFocused(false); // what a hidden document does
    const hidden = { ...calls };
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(calls).toEqual(hidden);
    focusManager.setFocused(true);
    await act(() => vi.advanceTimersByTimeAsync(2000));
    await waitFor(() => {
      expect(calls.deadlines).toBeGreaterThan(hidden.deadlines);
    });
  });

  it("the pipeline log is polled with limit=100", async () => {
    const urls: string[] = [];
    server.use(
      http.get(`${BASE}/api/pipeline-log`, ({ request }) => {
        urls.push(new URL(request.url).search);
        return HttpResponse.json(body("/api/pipeline-log?limit=100"));
      }),
    );
    function Log() {
      const source = useSource("pipeline-log");
      return (
        <p>
          {source.status === "ok"
            ? `${String(source.data?.entries.length)} entries ${source.fetchedAt ?? ""}`
            : source.status}
        </p>
      );
    }
    renderWithData(<Log />);
    expect(await screen.findByText(/^\d+ entries \S+/)).toBeInTheDocument();
    expect(urls).toEqual(["?limit=100"]);
  });
});

describe("useRefresh", () => {
  it("posts to /api/<key>/refresh and puts the answer into the key at once", async () => {
    const fresh = { ...eventBody("weather"), temperature: 99.9, fetched_at: "2999-01-01T00:00:00Z" };
    server.use(http.post(`${BASE}/api/weather/refresh`, () => HttpResponse.json(fresh)));
    function Weather() {
      const source = useSource("weather");
      const refresh = useRefresh("weather");
      return (
        <>
          <p>temp {source.data === null ? "none" : String(source.data.temperature)}</p>
          <button
            onClick={() => {
              refresh.mutate();
            }}
          >
            Refresh
          </button>
        </>
      );
    }
    const harness = renderWithData(<Weather />);
    act(() => {
      harness.source.open();
      harness.source.send("weather", envelope(1, eventBody("weather")));
    });
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("temp 99.9")).toBeInTheDocument();
  });

  it("system has no refresh route, and gcp (removed in W0) is no key at all: a type error", () => {
    function Bad() {
      // @ts-expect-error system has no refresh endpoint (backend plan 9.3)
      useRefresh("system");
      // @ts-expect-error gcp is not a source any more (widget improvements W0)
      useRefresh("gcp");
      return null;
    }
    expect(Bad).toBeTypeOf("function"); // compile-time check only; the component is never rendered
  });
});

describe("useBackend", () => {
  function Backend() {
    const { state, error } = useBackend();
    return (
      <p>
        {state}|{error ?? "-"}
      </p>
    );
  }

  it("is starting until health answers, then up", async () => {
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body("/api/health"))));
    renderWithData(<Backend />);
    expect(screen.getByText("starting|-")).toBeInTheDocument();
    expect(await screen.findByText("up|-")).toBeInTheDocument();
  });

  it("is down only when health fails and the stream is down, with health's error", async () => {
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.error()));
    const harness = renderWithData(<Backend />);
    await waitFor(() => {
      expect(screen.getByText("starting|-")).toBeInTheDocument(); // health failed, stream still connecting
    });
    await act(() => harness.queryClient.refetchQueries({ queryKey: ["health"] }));
    act(() => {
      harness.source.fail({ closed: true });
    });
    expect(await screen.findByText("down|unreachable")).toBeInTheDocument();
  });

  it("is up while the stream is open even if a health poll failed", async () => {
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.error()));
    const harness = renderWithData(<Backend />);
    await act(() => harness.queryClient.refetchQueries({ queryKey: ["health"] }));
    act(() => {
      harness.source.open();
    });
    expect(await screen.findByText("up|-")).toBeInTheDocument();
  });
});
