import * as RadixTooltip from "@radix-ui/react-tooltip";
import { render, type RenderResult } from "@testing-library/react";
import { onTestFinished } from "vitest";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import { createStream, type Stream } from "@/api/stream";
import { FakeEventSource } from "@/test/fake-event-source";
import type { Source } from "@/api/useSource";
import { PanelView } from "./Panel";
import type { PrivacyLevel } from "./privacy";
import { PRIVACY_LEVELS } from "./privacy";
import type { WidgetDefinition, WidgetSize } from "./types";

/** The Panel states a widget test covers: the four a source can be in. (The crash state is a separate test.) */
export type PanelState = "loading" | "unavailable" | "ok" | "stale";
export const PANEL_STATES: readonly PanelState[] = ["loading", "unavailable", "ok", "stale"];

/** Every state × privacy level: `it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => ...)`. */
export const PANEL_MATRIX: readonly (readonly [PanelState, PrivacyLevel])[] = PANEL_STATES.flatMap((state) =>
  PRIVACY_LEVELS.map((level) => [state, level] as const),
);

/** The clock every test panel sees, so ages are exact ("58 s ago"). */
export const TEST_NOW = Date.parse("2026-11-14T12:00:00Z");
/** A backend time `seconds` before `TEST_NOW`. */
export const fetchedAtAgo = (seconds: number): string => new Date(TEST_NOW - seconds * 1000).toISOString();

export interface SourceState {
  state: PanelState;
  /** The body, for `ok` and `stale`. */
  data?: unknown;
  /** The reason, for `unavailable` and `stale`. */
  error?: string | undefined;
  /** Seconds before `TEST_NOW` the data was fetched (default 58). */
  ageSeconds?: number;
}

/** A `useSource` result in the given state. */
export function makeSource({ state, data = null, error, ageSeconds = 58 }: SourceState): Source<unknown> {
  const base = { receivedAt: TEST_NOW, version: null };
  switch (state) {
    case "loading":
      return {
        ...base,
        status: "loading",
        data: null,
        stale: false,
        error: null,
        fetchedAt: null,
        receivedAt: null,
      };
    case "unavailable":
      return {
        ...base,
        status: "unavailable",
        data: null,
        stale: false,
        error: error ?? "no data yet",
        fetchedAt: null,
      };
    case "ok":
      return { ...base, status: "ok", data, stale: false, error: null, fetchedAt: fetchedAtAgo(ageSeconds) };
    case "stale":
      return {
        ...base,
        status: "ok",
        data,
        stale: true,
        error: error ?? "upstream timeout",
        fetchedAt: fetchedAtAgo(ageSeconds),
      };
  }
}

/**
 * Renders a widget definition inside its Panel in one state at one privacy level (the pattern every widget test uses):
 * `renderWidget(def, { state: "ok", data: body }, "semi")`, then query by role and text. `size` defaults to the
 * definition's `defaultSize`.
 */
export interface WidgetHarness extends RenderResult {
  /** The stream behind the Panel's DataProvider: a widget that reads a second key with `useSource` gets its events from here. */
  stream: Stream;
  source: FakeEventSource;
}

/**
 * Renders a widget definition inside its Panel in one state at one privacy level (the pattern every widget test uses):
 * `renderWidget(def, { state: "ok", data: body }, "semi")`, then query by role and text. `size` defaults to the
 * definition's `defaultSize`. The clock is pinned to `TEST_NOW` for the Panel and for any `useNow()` in the widget, and
 * a DataProvider is there, so a widget may call `useSource(secondKey)` (it starts `loading`; drive it through
 * `harness.source.send(key, { version, available, body, error })` after `harness.source.open()`).
 */
export function renderWidget(
  definition: WidgetDefinition,
  sourceState: SourceState,
  privacy: PrivacyLevel = "off",
  size: WidgetSize = definition.defaultSize,
): WidgetHarness {
  const stream = createStream({
    url: "http://127.0.0.1:8000/api/stream",
    EventSource: FakeEventSource,
    now: () => TEST_NOW,
  });
  onTestFinished(() => {
    stream.close();
  });
  const result = render(
    <DataProvider stream={stream} queryClient={createQueryClient()}>
      <RadixTooltip.Provider>
        <PanelView
          definition={definition}
          source={makeSource(sourceState)}
          privacy={privacy}
          size={size}
          now={TEST_NOW}
        />
      </RadixTooltip.Provider>
    </DataProvider>,
  );
  return { ...result, stream, source: FakeEventSource.latest };
}

/**
 * The private strings that appear anywhere in the document (portals and tooltips included, which a `container` scan
 * misses): in its text or in any attribute value. Empty means clean: `expect(privateLeaks([...])).toEqual([])`.
 */
export function privateLeaks(strings: readonly string[]): string[] {
  const found: string[] = [];
  const text = document.documentElement.textContent;
  for (const needle of strings) if (text.includes(needle)) found.push(`text: ${needle}`);
  for (const element of document.querySelectorAll("*"))
    for (const attribute of element.attributes)
      for (const needle of strings)
        if (attribute.value.includes(needle))
          found.push(`${element.tagName.toLowerCase()}[${attribute.name}]: ${needle}`);
  return found;
}
