import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Finance } from "@/api/schemas";
import okFixture from "@/api/__fixtures__/demo/ok.json";
import staleFixture from "@/api/__fixtures__/demo/stale.json";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import definition from "./index";
import { marketsMeta, pointTip, signedMoney } from "./Markets";

const ok = okFixture.routes["/api/finance"].body as unknown as Finance;
const stale = staleFixture.routes["/api/finance"].body as unknown as Finance;
const PRIVATE = ["VOO", "SCHD", "VANGUARD S&P 500 ETF", "SCHWAB US DIVIDEND ETF"];

function withTickers(change: number, extra: Partial<Finance> = {}): Finance {
  const voo = ok.tickers["VOO"];
  if (voo === undefined) throw new Error("fixture has no VOO");
  return {
    ...ok,
    tickers: { VOO: { ...voo, change, change_pct: change / 10, stale: false } },
    unavailable: {},
    ...extra,
  };
}

describe("Markets: every Panel state at every privacy level", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    const data = state === "stale" ? stale : ok;
    renderWidget(definition, { state, data: state === "ok" || state === "stale" ? data : null }, privacy);
    if (state === "loading") {
      expect(screen.getByText("Loading")).toBeInTheDocument();
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      return;
    }
    expect(screen.getAllByRole("listitem").length).toBeGreaterThanOrEqual(2);
    // The percent change stays visible at every level (V1).
    expect(screen.getByText("+0.2%")).toBeInTheDocument();
    expect(screen.getByText("+0.9%")).toBeInTheDocument();
    if (privacy !== "off") expect(privateLeaks(PRIVATE)).toEqual([]);
    if (state === "stale") expect(screen.getAllByText("Stale").length).toBeGreaterThanOrEqual(2);
  });
});

describe("Markets: the percent chip and the sparkline share one tone", () => {
  it.each([
    [5, "green", "up"],
    [0, "green", "up"],
    [-5, "red", "down"],
  ])("a change of %s is %s", (change, tone, word) => {
    renderWidget(definition, { state: "ok", data: withTickers(change) });
    const chip = screen.getByText(/%$/);
    expect(chip).toHaveAttribute("data-tone", tone);
    expect(screen.getByRole("group", { name: new RegExp(`, ${word}$`) })).toBeInTheDocument();
  });
});

describe("Markets: privacy rules (V1)", () => {
  it("off shows symbols and prices", () => {
    renderWidget(definition, { state: "ok", data: ok }, "off");
    expect(screen.getByText("VOO")).toBeInTheDocument();
    expect(screen.getByText("$612.35")).toBeInTheDocument();
    expect(screen.getByText("+$1.23")).toBeInTheDocument();
  });

  it("semi masks symbols and names but keeps prices and changes", () => {
    renderWidget(definition, { state: "ok", data: ok }, "semi");
    expect(privateLeaks(PRIVATE)).toEqual([]);
    expect(screen.getAllByRole("img", { name: "hidden" }).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("$612.35")).toBeInTheDocument();
    expect(screen.getByText("+$1.23")).toBeInTheDocument();
  });

  it("full masks prices and dollar changes too, but never the percent", () => {
    renderWidget(definition, { state: "ok", data: ok }, "full");
    expect(privateLeaks(PRIVATE)).toEqual([]);
    expect(screen.queryByText("$612.35")).not.toBeInTheDocument();
    expect(screen.queryByText("+$1.23")).not.toBeInTheDocument();
    expect(screen.queryByText(/\$/)).not.toBeInTheDocument();
    expect(screen.getByText("+0.2%")).toBeInTheDocument();
  });

  it("the sparkline label never names the symbol", () => {
    renderWidget(definition, { state: "ok", data: ok }, "off");
    for (const chart of screen.getAllByRole("group", { name: /^Price history/ }))
      expect(chart.getAttribute("aria-label")).not.toMatch(/VOO|SCHD/);
  });
});

describe("Markets: tooltip and stale rows", () => {
  it.each(["semi", "full"] as const)("the opened name tooltip leaks nothing at %s", async (level) => {
    const user = userEvent.setup();
    renderWidget(definition, { state: "ok", data: ok }, level);
    await user.tab();
    const trigger = screen.getByRole("button", { name: "Ticker 1 details" });
    await user.hover(trigger);
    expect(await screen.findAllByRole("tooltip")).not.toHaveLength(0);
    expect(privateLeaks(PRIVATE)).toEqual([]);
  });

  it("a stale ticker on a fresh source shows exactly one Stale pill, in its row", () => {
    const voo = ok.tickers["VOO"];
    if (voo === undefined) throw new Error("fixture has no VOO");
    const data = {
      ...ok,
      tickers: { VOO: { ...voo, stale: true }, SCHD: ok.tickers["SCHD"] as Finance["tickers"][string] },
    };
    renderWidget(definition, { state: "ok", data });
    expect(screen.getAllByText("Stale")).toHaveLength(1);
    expect(within(screen.getAllByRole("listitem")[0] as HTMLElement).getByText("Stale")).toBeInTheDocument();
  });
});

describe("Markets: content rules", () => {
  it("keeps the backend's order and labels the list", () => {
    renderWidget(definition, { state: "ok", data: ok });
    const rows = within(screen.getByRole("list", { name: "Tickers" })).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("VOO");
    expect(rows[1]).toHaveTextContent("SCHD");
  });

  it("describes direction in the chart label: up at change 0, down below", () => {
    renderWidget(definition, { state: "ok", data: withTickers(0) });
    expect(screen.getByRole("group", { name: /up$/ })).toBeInTheDocument();
  });

  it("a falling ticker shows a real minus sign and a down chart", () => {
    renderWidget(definition, { state: "ok", data: withTickers(-4) });
    expect(screen.getByRole("group", { name: /down$/ })).toBeInTheDocument();
    expect(screen.getByText("−$4.00")).toBeInTheDocument();
    expect(screen.getByText("−0.4%")).toBeInTheDocument();
  });

  it("lists unavailable symbols with their reason at off", () => {
    const data = withTickers(1, { unavailable: { XYZ: "no quote" } });
    renderWidget(definition, { state: "ok", data }, "off");
    const list = screen.getByRole("list", { name: "Unavailable symbols" });
    expect(list).toHaveTextContent("XYZ: no quote");
  });

  it("masks the symbol and its reason from semi up (a reason can name the symbol)", () => {
    const data = withTickers(1, { unavailable: { XYZ: "XYZ: last_price invalid" } });
    for (const level of ["semi", "full"] as const) {
      const { unmount } = renderWidget(definition, { state: "ok", data }, level);
      expect(privateLeaks(["XYZ", "last_price"])).toEqual([]);
      unmount();
    }
  });

  it("shows only unavailable symbols when no ticker has data", () => {
    renderWidget(definition, { state: "ok", data: { ...ok, tickers: {}, unavailable: { XYZ: "no quote" } } });
    expect(screen.queryByRole("list", { name: "Tickers" })).not.toBeInTheDocument();
    expect(screen.getByText(/no quote/)).toBeInTheDocument();
  });

  it("says so when nothing is tracked", () => {
    renderWidget(definition, { state: "ok", data: { ...ok, tickers: {}, unavailable: {} } });
    expect(screen.getByText("No symbols tracked")).toBeInTheDocument();
  });

  it("copes with an empty history and a flat one", () => {
    const voo = ok.tickers["VOO"];
    if (voo === undefined) throw new Error("fixture has no VOO");
    const data: Finance = {
      ...ok,
      tickers: { VOO: { ...voo, history: [] }, FLAT: { ...voo, symbol: "FLAT", history: [5, 5, 5] } },
    };
    renderWidget(definition, { state: "ok", data });
    expect(screen.getAllByRole("group", { name: /^Price history/ })).toHaveLength(1); // FLAT: inspectable
    expect(screen.getAllByRole("img", { name: /^Price history/ })).toHaveLength(1); // VOO: no points, a plain image
  });
});

describe("Markets: meta and formats", () => {
  it("meta is Today, or 2 days when a history spans two days", () => {
    expect(marketsMeta(ok)).toBe("Today");
    const voo = ok.tickers["VOO"];
    if (voo === undefined) throw new Error("fixture has no VOO");
    expect(marketsMeta({ ...ok, tickers: { VOO: { ...voo, history_period: "2d" } } })).toBe("2 days");
    expect(marketsMeta({ ...ok, tickers: {} })).toBe("Today");
  });

  it("shows the meta text in the panel header", () => {
    renderWidget(definition, { state: "ok", data: ok });
    expect(screen.getByText("Today")).toBeInTheDocument();
  });

  it("signedMoney signs like the percent, with zero and non-finite handled", () => {
    expect(signedMoney(1.234)).toBe("+$1.23");
    expect(signedMoney(-0.4)).toBe("−$0.40");
    expect(signedMoney(0)).toBe("$0.00");
    expect(signedMoney(0.001)).toBe("$0.00");
    expect(signedMoney(Number.NaN)).toBe("—");
  });
});

describe("Markets: hovering the line", () => {
  const local = (h: number, m: number) => new Date(2026, 10, 12, h, m).getTime() / 1000; // a Thursday
  const history = [100, 101, 102.5];
  const times = [local(14, 30), local(14, 35), local(14, 40)];
  function data(extra: Partial<Ticker> = {}): Finance {
    const voo = ok.tickers["VOO"];
    if (voo === undefined) throw new Error("fixture has no VOO");
    return {
      ...ok,
      tickers: { VOO: { ...voo, history, history_times: times, history_period: "1d", ...extra } },
      unavailable: {},
    };
  }
  type Ticker = Finance["tickers"][string];
  const chart = () => screen.getByRole("group", { name: /^Price history/ });
  const tip = () => screen.queryByTestId("spark-tip");

  it("shows the price, the change from the first point (money and percent) and the time", () => {
    renderWidget(definition, { state: "ok", data: data() });
    fireEvent.keyDown(chart(), { key: "End" });
    expect(tip()).toHaveTextContent("$102.50");
    expect(tip()).toHaveTextContent("+$2.50");
    expect(tip()).toHaveTextContent("+2.5%");
    expect(tip()).toHaveTextContent("14:40");
    expect(within(tip() as HTMLElement).getByText("+2.5%")).toHaveAttribute("data-tone", "green");
    fireEvent.keyDown(chart(), { key: "Home" });
    expect(tip()).toHaveTextContent("$100.00");
    expect(tip()).toHaveTextContent("$0.00");
    expect(tip()).toHaveTextContent("0.0%");
    expect(tip()).toHaveTextContent("14:30");
  });

  it("a fall is red with a real minus sign", () => {
    renderWidget(definition, { state: "ok", data: data({ history: [100, 98, 97.5] }) });
    fireEvent.keyDown(chart(), { key: "End" });
    expect(tip()).toHaveTextContent("−$2.50");
    expect(within(tip() as HTMLElement).getByText("−2.5%")).toHaveAttribute("data-tone", "red");
  });

  it("with a two-day history the time carries the weekday", () => {
    renderWidget(definition, { state: "ok", data: data({ history_period: "2d" }) });
    fireEvent.keyDown(chart(), { key: "End" });
    expect(tip()).toHaveTextContent("Thu 14:40");
  });

  it("an older payload without history_times, or with a different length, shows no time", () => {
    for (const history_times of [undefined, [1, 2]]) {
      const { unmount } = renderWidget(definition, {
        state: "ok",
        data: data(history_times === undefined ? { history_times: undefined } : { history_times }),
      });
      fireEvent.keyDown(chart(), { key: "End" });
      expect(tip()).toHaveTextContent("$102.50");
      expect(tip()?.textContent).not.toMatch(/\d\d:\d\d/);
      unmount();
    }
  });

  it("at the amounts level (full) the card has the percent and the time only, no price, no dollars", () => {
    renderWidget(definition, { state: "ok", data: data() }, "full");
    fireEvent.keyDown(chart(), { key: "End" });
    expect(tip()).toHaveTextContent("+2.5%");
    expect(tip()).toHaveTextContent("14:40");
    expect(tip()?.textContent).not.toMatch(/\$|102|2\.50/);
    expect(privateLeaks(PRIVATE)).toEqual([]);
  });

  it("at semi (names masked only) the amounts still show", () => {
    renderWidget(definition, { state: "ok", data: data() }, "semi");
    fireEvent.keyDown(chart(), { key: "End" });
    expect(tip()).toHaveTextContent("$102.50");
  });

  it("the keyboard announcement says the same, and masks the same way", async () => {
    renderWidget(definition, { state: "ok", data: data() }, "off");
    fireEvent.keyDown(chart(), { key: "End" });
    await waitFor(() => {
      expect(screen.getByTestId("spark-live")).toHaveTextContent("$102.50, +$2.50, +2.5%, 14:40");
    });
  });

  it("the announcement at full has no amounts", async () => {
    renderWidget(definition, { state: "ok", data: data() }, "full");
    fireEvent.keyDown(chart(), { key: "End" });
    await waitFor(() => {
      expect(screen.getByTestId("spark-live")).toHaveTextContent("+2.5%, 14:40");
    });
    expect(screen.getByTestId("spark-live").textContent).not.toMatch(/\$/);
  });

  it("pointTip: a first value of 0 gives 0% rather than a division by zero", () => {
    const tipFor = pointTip({ index: 1, value: 5, time: null, first: 0 }, "1d", false);
    expect(tipFor.text).toBe("$5.00, +$5.00, 0.0%");
  });

  it("leaving the line hides the card", () => {
    renderWidget(definition, { state: "ok", data: data() });
    fireEvent.keyDown(chart(), { key: "End" });
    fireEvent.blur(chart());
    expect(tip()).toBeNull();
  });
});
