import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { Finance } from "@/api/schemas";
import { LAYOUTS_KEY } from "@/layout/api";
import { useEditStore } from "@/layout/edit/store";
import { useLayoutNotice } from "@/layout/actions";
import type { Layout, LayoutItem } from "@/layout/schema";
import { useLayoutStore } from "@/layout/store";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { CardContext } from "../card";
import marketsDef from "../markets";
import { Panel } from "../Panel";
import type { PrivacyLevel } from "../privacy";

const BASE = "http://127.0.0.1:8000";
const finance = loadCapture("ok").routes["/api/finance"]?.body as unknown as Finance;
const TYPE_LEVEL = { symbols: ["VOO", "SCHD"] };
const initialStore = useLayoutStore.getState();

const card = (id: string, symbols?: string[]): LayoutItem => ({
  id,
  widget: "markets",
  x: 0,
  y: 0,
  w: 4,
  h: 4,
  ...(symbols === undefined ? {} : { settings: { symbols } }),
});
const mine = (...items: LayoutItem[]): Layout => ({ id: "mine", name: "Mine", hint: "", version: 2, items });

interface Calls {
  layoutPuts: { layouts: Layout[]; active: string | null }[];
  settingsPuts: { widget: string; body: unknown }[];
}

function backend(
  options: { layouts?: () => Response; settings?: () => Response; typeLevel?: unknown } = {},
): Calls {
  const calls: Calls = { layoutPuts: [], settingsPuts: [] };
  server.use(
    http.get(`${BASE}/api/widget-settings`, () =>
      HttpResponse.json({
        settings: {
          markets: options.typeLevel ?? TYPE_LEVEL,
          weather: { location: { name: "B", latitude: 1, longitude: 2 } },
        },
        defaults: { markets: TYPE_LEVEL },
      }),
    ),
    http.put(`${BASE}/api/layouts`, async ({ request }) => {
      const body = (await request.json()) as Calls["layoutPuts"][number];
      calls.layoutPuts.push(body);
      return options.layouts?.() ?? HttpResponse.json(body);
    }),
    http.put(`${BASE}/api/widget-settings/:widget`, async ({ request, params }) => {
      const body = (await request.json()) as Record<string, unknown>;
      calls.settingsPuts.push({ widget: String(params["widget"]), body });
      return options.settings?.() ?? HttpResponse.json(body);
    }),
    http.get(`${BASE}/api/finance/:symbol`, ({ params }) =>
      HttpResponse.json({ ...Object.values(finance.tickers)[0], symbol: String(params["symbol"]) }),
    ),
  );
  return calls;
}

function mount(items: LayoutItem[], privacy: PrivacyLevel = "off") {
  const layouts = [mine(...items)];
  useLayoutStore.setState({ layouts: [...initialStore.layouts, ...layouts], activeId: "mine" });
  const harness = renderWithData(
    <RadixTooltip.Provider>
      {items.map((item) => (
        <CardContext
          key={item.id}
          value={{
            layoutId: "mine",
            item:
              useLayoutStore
                .getState()
                .layouts.find((l) => l.id === "mine")
                ?.items.find((i) => i.id === item.id) ?? item,
          }}
        >
          <div data-testid={item.id}>
            <Panel definition={marketsDef} privacy={privacy} size={marketsDef.defaultSize} />
          </div>
        </CardContext>
      ))}
    </RadixTooltip.Provider>,
  );
  harness.queryClient.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
  act(() => {
    harness.source.open();
    harness.source.send("finance", { version: 1, available: true, body: finance, error: null });
  });
  return harness;
}

const gear = (testId: string) =>
  within(screen.getByTestId(testId)).getByRole("button", { name: "Markets settings" });
const symbolsList = () => screen.findByRole("list", { name: "Symbols" });

beforeEach(() => {
  useLayoutNotice.setState({ error: null });
});
afterEach(() => {
  useLayoutStore.setState(initialStore, true);
  useEditStore.getState().end();
});

describe("the settings dialog bound to a card", () => {
  it("says it applies to this card only, shows this card's own symbols and has a 'Set as default' checkbox", async () => {
    backend();
    const user = userEvent.setup();
    mount([card("m1", ["VOO"]), card("m2", ["SCHD"])]);
    await user.click(gear("m1"));
    const dialog = screen.getByRole("dialog", { name: "Markets settings" });
    expect(within(dialog).getByText(/Applies to this card only/)).toBeInTheDocument();
    const list = await symbolsList();
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    expect(within(list).getByText("VOO")).toBeInTheDocument();
    expect(within(dialog).getByRole("checkbox", { name: "Set as default for new cards" })).not.toBeChecked();
  });

  it("a card without settings starts from the type-level settings", async () => {
    backend({ typeLevel: { symbols: ["VOO", "SCHD", "QQQ"] } });
    const user = userEvent.setup();
    mount([card("m1")]);
    await user.click(gear("m1"));
    expect(within(await symbolsList()).getAllByRole("listitem")).toHaveLength(3);
  });

  it("Save writes the card's settings into the layout with one PUT (and the other cards' too: the migration), and no settings PUT", async () => {
    const calls = backend();
    const user = userEvent.setup();
    mount([card("m1", ["VOO"]), card("m2")]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.type(screen.getByRole("textbox", { name: "Add a symbol" }), "aapl{Enter}");
    await waitFor(() => {
      expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(2);
    });
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.layoutPuts).toHaveLength(1);
    const saved = calls.layoutPuts[0]?.layouts.find((layout) => layout.id === "mine");
    expect(saved?.items.map((item) => item.settings)).toEqual([
      { symbols: ["VOO", "AAPL"] },
      TYPE_LEVEL, // the other card took the type-level settings when the layout was saved
    ]);
    expect(calls.settingsPuts).toEqual([]);
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toEqual({
      symbols: ["VOO", "AAPL"],
    });
  });

  it("'Set as default for new cards' also saves the type-level settings, after the card", async () => {
    const calls = backend();
    const user = userEvent.setup();
    mount([card("m1", ["VOO", "SCHD"])]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(screen.getByRole("checkbox", { name: "Set as default for new cards" }));
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.layoutPuts).toHaveLength(1);
    expect(calls.settingsPuts).toEqual([{ widget: "markets", body: { symbols: ["VOO"] } }]);
  });

  it("Save is available for 'Set as default' alone, with nothing else changed", async () => {
    const calls = backend();
    const user = userEvent.setup();
    mount([card("m1", ["VOO"])]);
    await user.click(gear("m1"));
    await symbolsList();
    expect(screen.getByRole("button", { name: /^Sav/ })).toBeDisabled();
    await user.click(screen.getByRole("checkbox", { name: "Set as default for new cards" }));
    expect(screen.getByRole("button", { name: /^Sav/ })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.settingsPuts).toEqual([{ widget: "markets", body: { symbols: ["VOO"] } }]);
  });

  it("refuses a change that would pass 16 symbols across all cards, with a message and nothing sent", async () => {
    const calls = backend();
    const user = userEvent.setup();
    const many = (from: number) => Array.from({ length: 8 }, (_, n) => `S${String(from + n)}`);
    mount([card("m1", ["VOO"]), card("m2", many(0)), card("m3", many(8))]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.type(screen.getByRole("textbox", { name: "Add a symbol" }), "aapl{Enter}");
    await waitFor(() => {
      expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(2);
    });
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/at most 16 different symbols/);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(calls.layoutPuts).toEqual([]);
    expect(calls.settingsPuts).toEqual([]);
  });

  it("a refused save (the backend says no) keeps the dialog open with the reason and puts the layout back", async () => {
    const calls = backend({
      layouts: () =>
        HttpResponse.json({ detail: { message: "invalid layouts", error: "invalid x" } }, { status: 422 }),
    });
    const user = userEvent.setup();
    mount([card("m1", ["VOO"])]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.type(screen.getByRole("textbox", { name: "Add a symbol" }), "aapl{Enter}");
    await waitFor(() => {
      expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(2);
    });
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/refused your layouts/);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(calls.layoutPuts).toHaveLength(1);
    expect(calls.settingsPuts).toEqual([]);
    // rolled back: the card is as it was
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toEqual({
      symbols: ["VOO"],
    });
    // and the user can retry or cancel; Cancel closes
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("a failed default save says the card was saved and the default was not", async () => {
    const calls = backend({
      settings: () =>
        HttpResponse.json(
          { detail: { message: "settings not writable", error: "OSError" } },
          { status: 503 },
        ),
    });
    const user = userEvent.setup();
    mount([card("m1", ["VOO", "SCHD"])]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(screen.getByRole("checkbox", { name: "Set as default for new cards" }));
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /Saved for this card\. Couldn't set the default/,
    );
    expect(calls.layoutPuts).toHaveLength(1);
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toEqual({
      symbols: ["VOO"],
    });
  });

  it("nothing can close the dialog while the layout save is in flight", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const calls = backend();
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        const body = (await request.json()) as Calls["layoutPuts"][number];
        calls.layoutPuts.push(body);
        await gate;
        return HttpResponse.json(body);
      }),
    );
    const user = userEvent.setup();
    mount([card("m1", ["VOO", "SCHD"])]);
    await user.click(gear("m1"));
    await symbolsList();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    await screen.findByRole("button", { name: "Saving…" });
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    release();
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("while that layout is being edited the change joins the edit draft: nothing is sent until Done, and it can be undone", async () => {
    const calls = backend();
    const user = userEvent.setup();
    const items = [card("m1", ["VOO", "SCHD"])];
    mount(items);
    act(() => {
      useEditStore.getState().begin("mine", items);
    });
    await user.click(gear("m1"));
    await symbolsList();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.layoutPuts).toEqual([]);
    expect(useEditStore.getState().draft[0]?.settings).toEqual({ symbols: ["VOO"] });
    act(() => {
      useEditStore.getState().undo();
    });
    expect(useEditStore.getState().draft[0]?.settings).toEqual({ symbols: ["VOO", "SCHD"] });
  });

  it("the cap counts the draft of the layout being edited, not what was last saved", async () => {
    backend();
    const user = userEvent.setup();
    const many = (from: number) => Array.from({ length: 8 }, (_, n) => `S${String(from + n)}`);
    const items = [card("m1", ["VOO"]), card("m2", many(0)), card("m3", ["X"])];
    mount(items);
    act(() => {
      useEditStore.getState().begin("mine", items);
      useEditStore.getState().setItemSettings("m3", { symbols: many(8) });
    });
    await user.click(gear("m1"));
    await symbolsList();
    await user.type(screen.getByRole("textbox", { name: "Add a symbol" }), "aapl{Enter}");
    await waitFor(() => {
      expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(2);
    });
    await user.click(screen.getByRole("button", { name: /^Sav/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/at most 16 different symbols/);
  });

  it("opens at every privacy level, hiding this card's symbols until 'Show values'", async () => {
    backend();
    const user = userEvent.setup();
    mount([card("m1", ["VOO"])], "semi");
    await user.click(gear("m1"));
    await symbolsList();
    expect(screen.getByRole("button", { name: "Show values" })).toBeInTheDocument();
    expect(within(screen.getByRole("dialog")).queryByText("VOO")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show values" }));
    expect(within(screen.getByRole("dialog")).getByText("VOO")).toBeInTheDocument();
  });
});
