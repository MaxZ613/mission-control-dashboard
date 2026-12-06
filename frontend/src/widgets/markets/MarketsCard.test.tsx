import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import okFixture from "@/api/__fixtures__/demo/ok.json";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import type { Finance } from "@/api/schemas";
import { createStream } from "@/api/stream";
import type { LayoutItem } from "@/layout/schema";
import { FakeEventSource } from "@/test/fake-event-source";
import { server } from "@/test/server";
import { CardContext } from "../card";
import { PanelView } from "../Panel";
import type { PrivacyLevel } from "../privacy";
import { makeSource, privateLeaks, TEST_NOW } from "../test-utils";
import definition from "./index";
import { splitSymbols } from "./Markets";

const BASE = "http://127.0.0.1:8000";
const ok = okFixture.routes["/api/finance"].body as unknown as Finance;
const voo = ok.tickers["VOO"];
const schd = ok.tickers["SCHD"];
if (voo === undefined || schd === undefined) throw new Error("fixture needs VOO and SCHD");
const aapl = { ...voo, symbol: "AAPL", name: "APPLE INC", price: 190.5 };

/** A payload with VOO, SCHD and AAPL (in that order), plus whatever `patch` says. */
const payload = (patch: Partial<Finance> = {}): Finance => ({
  ...ok,
  tickers: { VOO: voo, SCHD: schd, AAPL: aapl },
  unavailable: {},
  ...patch,
});

const item = (id: string, symbols?: string[]): LayoutItem => ({
  id,
  widget: "markets",
  x: 0,
  y: 0,
  w: 4,
  h: 4,
  ...(symbols === undefined ? {} : { settings: { symbols } }),
});

function mountCards(items: LayoutItem[], data: Finance, privacy: PrivacyLevel = "off") {
  const stream = createStream({
    url: `${BASE}/api/stream`,
    EventSource: FakeEventSource,
    now: () => TEST_NOW,
  });
  const result = render(
    <DataProvider stream={stream} queryClient={createQueryClient()}>
      <RadixTooltip.Provider>
        {items.map((card) => (
          <CardContext key={card.id} value={{ layoutId: "mine", item: card }}>
            <section aria-label={card.id}>
              <PanelView
                definition={definition}
                source={makeSource({ state: "ok", data })}
                privacy={privacy}
                size={definition.defaultSize}
                now={TEST_NOW}
              />
            </section>
          </CardContext>
        ))}
      </RadixTooltip.Provider>
    </DataProvider>,
  );
  return { ...result, stream };
}

const symbolsIn = (name: string): string[] =>
  within(screen.getByRole("region", { name }))
    .queryAllByRole("button", { name: /^[A-Z]/ })
    .map((button) => button.textContent)
    .filter((text) => /^[A-Z0-9.^=-]+$/.test(text));

describe("splitSymbols", () => {
  it("without a list keeps everything the payload holds, as in stage 1", () => {
    const split = splitSymbols(payload({ unavailable: { ZZ: "no data" } }), null);
    expect(split.rows.map((t) => t.symbol)).toEqual(["VOO", "SCHD", "AAPL"]);
    expect(split.missing).toEqual([["ZZ", "no data"]]);
    expect(split.capped).toEqual([]);
    expect(split.pending).toEqual([]);
  });

  it("with a list shows those symbols in that order, and sorts the rest into the four kinds", () => {
    const data = payload({ unavailable: { BAD: "last_price invalid" }, capped: ["OVER"] });
    const split = splitSymbols(data, ["AAPL", "VOO", "BAD", "OVER", "NEW"]);
    expect(split.rows.map((t) => t.symbol)).toEqual(["AAPL", "VOO"]);
    expect(split.missing).toEqual([["BAD", "last_price invalid"]]);
    expect(split.capped).toEqual(["OVER"]);
    expect(split.pending).toEqual(["NEW"]);
  });

  it("a payload from before `capped` existed has nothing capped: an unknown symbol is just pending", () => {
    expect(splitSymbols(payload(), ["NEW"]).pending).toEqual(["NEW"]);
  });
});

describe("Markets on a card with its own symbols", () => {
  it("shows only its symbols, in its own order", () => {
    mountCards([item("m1", ["AAPL", "VOO"])], payload());
    expect(symbolsIn("m1")).toEqual(["AAPL", "VOO"]);
  });

  it("two cards on one payload each show their own symbols", () => {
    mountCards([item("m1", ["VOO"]), item("m2", ["SCHD", "AAPL"])], payload());
    expect(symbolsIn("m1")).toEqual(["VOO"]);
    expect(symbolsIn("m2")).toEqual(["SCHD", "AAPL"]);
  });

  it("a symbol the payload does not have yet is a quiet note, not a crash or a blank card", () => {
    mountCards([item("m1", ["VOO", "NEW"])], payload());
    expect(symbolsIn("m1")).toEqual(["VOO"]);
    expect(screen.getByText("Waiting for data on 1 symbol…")).toBeInTheDocument();
  });

  it("a symbol the backend could not get is listed with its reason", () => {
    mountCards([item("m1", ["VOO", "BAD"])], payload({ unavailable: { BAD: "last_price invalid" } }));
    const list = screen.getByRole("list", { name: "Unavailable symbols" });
    expect(within(list).getByRole("listitem")).toHaveTextContent("BAD: last_price invalid");
  });

  it("a symbol the backend does not track says 'Not tracked: too many symbols'", () => {
    mountCards([item("m1", ["VOO", "OVER"])], payload({ capped: ["OVER"] }));
    expect(screen.getByRole("note")).toHaveTextContent("Not tracked: too many symbols (OVER)");
    expect(symbolsIn("m1")).toEqual(["VOO"]);
  });

  it("names no capped symbol at semi or full", () => {
    for (const privacy of ["semi", "full"] as const) {
      const { unmount } = mountCards(
        [item("m1", ["VOO", "OVERCAP"])],
        payload({ capped: ["OVERCAP"] }),
        privacy,
      );
      expect(screen.getByRole("note")).toHaveTextContent("Not tracked: too many symbols");
      expect(privateLeaks(["VOO", "OVERCAP", "VANGUARD S&P 500 ETF"])).toEqual([]);
      unmount();
    }
  });

  it("two cards: only the one with the capped symbol shows the note", () => {
    mountCards([item("m1", ["VOO"]), item("m2", ["OVER"])], payload({ capped: ["OVER"] }));
    expect(within(screen.getByRole("region", { name: "m1" })).queryByRole("note")).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "m2" })).getByRole("note")).toBeInTheDocument();
  });

  it("a card whose symbols are all missing says no symbols are tracked only when it has none at all", () => {
    mountCards([item("m1", ["NEW"])], payload());
    expect(screen.queryByText("No symbols tracked")).not.toBeInTheDocument();
  });

  it("per-card rows survive a new payload (the stream moves on, the card keeps its symbols)", () => {
    const { rerender, stream } = mountCards([item("m1", ["SCHD"])], payload());
    expect(symbolsIn("m1")).toEqual(["SCHD"]);
    rerender(
      <DataProvider stream={stream} queryClient={createQueryClient()}>
        <RadixTooltip.Provider>
          <CardContext value={{ layoutId: "mine", item: item("m1", ["SCHD"]) }}>
            <section aria-label="m1">
              <PanelView
                definition={definition}
                source={makeSource({ state: "ok", data: payload({ tickers: { VOO: voo, SCHD: schd } }) })}
                privacy="off"
                size={definition.defaultSize}
                now={TEST_NOW}
              />
            </section>
          </CardContext>
        </RadixTooltip.Provider>
      </DataProvider>,
    );
    expect(symbolsIn("m1")).toEqual(["SCHD"]);
  });
});

describe("Markets on a card without its own symbols", () => {
  it("follows the type-level settings, and shows nothing of the others while they load", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({
          settings: { markets: { symbols: ["AAPL"] } },
          defaults: { markets: { symbols: ["VOO"] } },
        }),
      ),
    );
    mountCards([item("m1")], payload());
    expect(screen.queryByRole("list", { name: "Tickers" })).not.toBeInTheDocument(); // loading: nothing yet
    await waitFor(() => {
      expect(symbolsIn("m1")).toEqual(["AAPL"]);
    });
  });

  it("falls back to everything the payload holds when the settings cannot be read", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () => HttpResponse.json({ nope: true }, { status: 500 })),
    );
    mountCards([item("m1")], payload());
    await waitFor(() => {
      expect(symbolsIn("m1")).toEqual(["VOO", "SCHD", "AAPL"]);
    });
  });

  it("a card with settings that fail the schema uses the type-level ones", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({ settings: { markets: { symbols: ["SCHD"] } }, defaults: {} }),
      ),
    );
    mountCards([{ ...item("m1"), settings: { symbols: [] } }], payload());
    await waitFor(() => {
      expect(symbolsIn("m1")).toEqual(["SCHD"]);
    });
  });

  it("does not ask the backend for settings when the card has its own", async () => {
    let asked = 0;
    server.use(
      http.get(`${BASE}/api/widget-settings`, () => {
        asked += 1;
        return HttpResponse.json({ settings: {}, defaults: {} });
      }),
    );
    mountCards([item("m1", ["VOO"])], payload());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(asked).toBe(0);
  });
});
