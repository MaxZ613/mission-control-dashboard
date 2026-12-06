import * as RadixTooltip from "@radix-ui/react-tooltip";
import { render, type RenderResult } from "@testing-library/react";
import { http, HttpHandler, HttpResponse } from "msw";
import type { ReactElement } from "react";
import { onTestFinished } from "vitest";
import { loadCapture, type Json } from "@/api/__fixtures__/load";
import { AppDataProvider, createAppData, type AppData } from "@/api/AppData";
import { createQueryClient } from "@/api/DataProvider";
import { createStream } from "@/api/stream";
import { setWindowSignals } from "@/alerts/taskbar";
import { PRESETS, useLayoutStore, usePresetVersions } from "@/layout";
import { DEFAULT_SETTINGS, SettingsThemeProvider, useSettings } from "@/settings";
import { FakeEventSource } from "@/test/fake-event-source";
import { server } from "@/test/server";
import { useAgentsView } from "./agentsView";

export const BASE = "http://127.0.0.1:8000";

/** The demo server's captured answers (`ok` or `stale`), by route. */
export const capture = (scenario: "ok" | "stale") => loadCapture(scenario);
export const healthBody = (scenario: "ok" | "stale"): Json =>
  capture(scenario).routes["/api/health"]?.body ?? null;

/** Serves every polled route from the captured demo answers, so a shell test never reaches the network. */
export function mockApi(scenario: "ok" | "stale" = "ok"): void {
  const routes = capture(scenario).routes;
  server.use(
    ...(["/api/health", "/api/deadlines"] as const).map((path) =>
      http.get(`${BASE}${path}`, () => HttpResponse.json(routes[path]?.body ?? null)),
    ),
    http.get(`${BASE}/api/pipeline-log`, () =>
      HttpResponse.json(routes["/api/pipeline-log?limit=100"]?.body ?? null),
    ),
    // wi-e: Focus shows Stage progress; not in the captures yet, so an empty list (no launch repos)
    http.get(`${BASE}/api/stage-progress`, () =>
      HttpResponse.json(
        routes["/api/stage-progress"]?.body ?? {
          projects: [],
          reason: "no launch repos",
          generated_at: "2026-11-22T12:00:00Z",
        },
      ),
    ),
    // wi-d: Focus also shows Build and test health (placed at the wi-d merge); an empty list, as above
    http.get(`${BASE}/api/test-health`, () =>
      HttpResponse.json(
        routes["/api/test-health"]?.body ?? {
          projects: [],
          available: false,
          reason: "no launch repos",
          generated_at: "2026-11-22T12:00:00Z",
        },
      ),
    ),
  );
}

/** `GET /api/layouts` answers "nothing saved" (the shell loads it at start). A test that needs saved layouts calls `server.use` after this. */
export function mockLayouts(document: Json = { version: 2, active: null, layouts: [] }): void {
  server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.json(document)));
  // Saving (layout management) is answered with what was sent, as the backend does, unless the test already set its own
  // PUT handler before rendering (MSW's newest handler wins, so adding ours after it would hide it).
  const ownPut = server
    .listHandlers()
    .some(
      (h) =>
        h instanceof HttpHandler && h.info.method === "PUT" && String(h.info.path).endsWith("/api/layouts"),
    );
  if (!ownPut)
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) =>
        HttpResponse.json((await request.json()) as Json),
      ),
    );
}

/** Back to a fresh app: default settings (privacy off), Overview, nothing saved. */
export function resetStores(): void {
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
  useAgentsView.setState({ mode: "page", onPage: false });
  usePresetVersions.setState({ known: {}, unsure: {} }); // SS: no preset copy has a recorded version
  setWindowSignals(undefined); // SS: the next taskbar dot and title start from "nothing shown"
}

export interface AppHarness extends RenderResult {
  data: AppData;
  /** The fake connection behind the current stream. */
  source: () => FakeEventSource;
}

/** Renders `ui` as `main.tsx` does: settings theme, one tooltip provider, and the app's data on a FakeEventSource. */
export function renderApp(ui: ReactElement): AppHarness {
  mockLayouts();
  const data = createAppData(createQueryClient(), (url) =>
    createStream({ url, EventSource: FakeEventSource }),
  );
  onTestFinished(() => {
    data.getStream().close();
  });
  const result = render(
    <SettingsThemeProvider>
      <RadixTooltip.Provider>
        <AppDataProvider data={data}>{ui}</AppDataProvider>
      </RadixTooltip.Provider>
    </SettingsThemeProvider>,
  );
  return { ...result, data, source: () => FakeEventSource.latest };
}

/** Makes `matchMedia` answer `matches` for the queries in `matching` (jsdom has none). */
export function stubMedia(matching: readonly string[]): void {
  window.matchMedia = (query: string) =>
    ({
      matches: matching.includes(query),
      media: query,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }) as unknown as MediaQueryList;
}
export function unstubMedia(): void {
  // @ts-expect-error jsdom has no matchMedia: deleting restores that
  delete window.matchMedia;
}
