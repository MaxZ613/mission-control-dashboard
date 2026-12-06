import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import type { AgentsUsage, LaunchItem } from "@/api/agents";
import { BANNED_WORDS, findIn } from "@/loops/scan";
import { FIXTURE_ROWS, loopsHandlers } from "@/loops/testing";
import { mockApi } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  launchesBody,
  launchItem,
  signedJson,
  total,
  usageBody,
} from "@/test/agents";
import { server } from "@/test/server";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import { renderCard } from "../quick-launch/testCard";
import { NO_LIMIT_HINT, PARTS_NOTE } from "./AiSpend";
import def from "./index";
import {
  aiSpendSettingsSchema,
  limitState,
  limitText,
  LAUNCHES_CAP,
  launchedSpend,
  loopSpend,
  windowSince,
  windowSpend,
  type Spend,
} from "./spend";

/* C8: AI spend and limits: the totals, the limit lines (under, close, over, unknown), the hidden-amounts words, the parts. */

const priced = (usd: number, complete = true) => ({
  usd,
  complete,
  basis: "list_price",
  label: "estimate (API list price)",
  priced_requests: complete ? 1 : 0,
  requests: 1,
});

/** Claude and Antigravity: today's and the week's costs split over the two kinds. */
function spendBody(today: number | null, week: number | null, complete = true): AgentsUsage {
  const half = (usd: number | null) => (usd === null ? {} : priced(usd / 2, complete));
  return usageBody({
    "claude-code": [total(1000, half(today)), total(9000, half(week)), total(500, half(today))],
    antigravity: [total(1000, half(today)), total(9000, half(week)), total(500, half(today))],
  });
}

/** What the server sends at privacy full: amounts null and marked masked. */
function maskedBody(): AgentsUsage {
  const masked = { usd: null, complete: true, priced_requests: 1, requests: 1, masked: true };
  return usageBody({ "claude-code": [total(1000, masked), total(9000, masked), total(500, masked)] });
}

const NORMAL = spendBody(8.4, 31.5);
const usage = (data: AgentsUsage) => ({ state: "ok" as const, data });
const LIMITS = { daily: 10, weekly: 50 };

const row = (name: string) => screen.getByRole("region", { name });
/** A line whose whole text is `text` (its amounts sit in their own elements). */
const line = (text: string) => (_: string, element: Element | null) =>
  element?.tagName === "P" && element.textContent === text;

beforeEach(() => {
  mockApi();
  server.use(
    ...agentsHandlers({ launches: launchesBody() }),
    http.get("http://127.0.0.1:8000/api/widget-settings", () =>
      Response.json({ settings: {}, defaults: {} }),
    ),
  );
});

describe("ai spend: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    const data = privacy === "full" ? maskedBody() : NORMAL;
    renderWidget(def, { state, data, error: state === "unavailable" ? "unreachable" : undefined }, privacy);
    const panel = screen.getByRole("region", { name: "AI spend and limits" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.queryByRole("region", { name: "Today" })).not.toBeInTheDocument();
      return;
    }
    if (privacy === "full") {
      expect(within(row("Today")).getByText("amount hidden")).toBeInTheDocument();
      expect(privateLeaks(["$8.40", "$31.50", "8.40", "31.50"])).toEqual([]);
    } else {
      expect(within(row("Today")).getByText("$8.40")).toBeInTheDocument();
      expect(within(row("Last 7 days")).getByText("$31.50")).toBeInTheDocument();
    }
    expect(screen.getByText(NO_LIMIT_HINT)).toBeInTheDocument(); // off a layout: no card, no limits
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });
});

describe("ai spend: against the card's limits", () => {
  it.each([
    [3, "$3.00 of $10 today: under your limit."],
    [8.4, "$8.40 of $10 today: close to your limit."],
    [10, "$10.00 of $10 today: over your limit."],
    [12.1, "$12.10 of $10 today: over your limit."],
  ])("today at $%s: %s", async (today, expected) => {
    renderCard(def, usage(spendBody(today, 20)), "off", { settings: LIMITS });
    expect(await within(row("Today")).findByText(line(expected))).toBeInTheDocument();
    expect(
      within(row("Last 7 days")).getByText(line("$20.00 of $50 in the last 7 days: under your limit.")),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_LIMIT_HINT)).not.toBeInTheDocument();
  });

  it("the week close to its limit warns too", async () => {
    renderCard(def, usage(spendBody(1, 45)), "off", { settings: LIMITS });
    expect(
      await within(row("Last 7 days")).findByText(
        line("$45.00 of $50 in the last 7 days: close to your limit."),
      ),
    ).toBeInTheDocument();
  });

  it("a limit only for today: the week has no line", async () => {
    renderCard(def, usage(NORMAL), "off", { settings: { daily: 10 } });
    await within(row("Today")).findByText(/close to your limit/);
    expect(within(row("Last 7 days")).queryByText(/limit/)).not.toBeInTheDocument();
  });

  it("partly priced and under the limit: says it may be more", async () => {
    renderCard(def, usage(spendBody(2, 20, false)), "off", { settings: LIMITS });
    expect(
      await within(row("Today")).findByText(
        line("at least $2.00 of $10 today: under your limit. Some usage has no price, so it may be more."),
      ),
    ).toBeInTheDocument();
    expect(within(row("Today")).getByText("at least")).toBeInTheDocument(); // the headline says it is a floor too
  });

  it("nothing priced: it can't be checked", async () => {
    renderCard(def, usage(spendBody(null, null)), "off", { settings: LIMITS });
    expect(await within(row("Today")).findByText("no priced usage")).toBeInTheDocument();
    expect(
      within(row("Today")).getByText(/No price for this usage yet, so it can't be checked against your/),
    ).toHaveTextContent("against your $10 limit.");
  });

  it("at privacy semi the amounts still show (only full hides them)", async () => {
    renderCard(def, usage(NORMAL), "semi", { settings: LIMITS });
    expect(
      await within(row("Today")).findByText(line("$8.40 of $10 today: close to your limit.")),
    ).toBeInTheDocument();
  });

  it('at privacy full: "amount hidden", no limit state, no amount, and nothing asked at another level', async () => {
    const asked: string[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/usage`, ({ request }) => {
        asked.push(new URL(request.url).searchParams.get("privacy") ?? "");
        return signedJson(request, maskedBody());
      }),
    );
    renderCard(def, usage(maskedBody()), "full", { settings: LIMITS });
    expect(await within(row("Today")).findByText("amount hidden")).toBeInTheDocument();
    expect(within(row("Last 7 days")).getByText("amount hidden")).toBeInTheDocument();
    expect(within(row("Today")).queryByText(/limit/)).not.toBeInTheDocument();
    expect(within(row("Last 7 days")).queryByText(/limit/)).not.toBeInTheDocument();
    await screen.findByText(
      (_, el) =>
        el?.tagName === "LI" &&
        el.textContent.startsWith("No launched agent runs") &&
        !el.textContent.includes("reading"),
    );
    expect(asked).not.toContain("semi");
    expect(privateLeaks(["$8.40", "$10", "$50", "10.00", "50.00"])).toEqual([]);
  });

  it("at privacy full with empty usage and limits set: the server's level hides it all the same", async () => {
    const empty: AgentsUsage = { ...usageBody(), privacy: "full" };
    expect(windowSpend(empty, "today").masked).toBe(false); // an empty window carries no mask flag
    renderCard(def, usage(empty), "full", { settings: LIMITS });
    expect(await within(row("Today")).findByText("amount hidden")).toBeInTheDocument();
    expect(within(row("Last 7 days")).getByText("amount hidden")).toBeInTheDocument();
    for (const name of ["Today", "Last 7 days"]) expect(row(name)).not.toHaveTextContent(/limit/i);
    expect(privateLeaks(["$0.00", "$10", "$50"])).toEqual([]);
  });

  it("the gear at privacy full: the limits are hidden until Show values, and no 'Set as default'", async () => {
    const user = userEvent.setup();
    renderCard(def, usage(maskedBody()), "full", { settings: { daily: 12.5, weekly: 75 } });
    await user.click(screen.getByRole("button", { name: "AI spend and limits settings" }));
    const dialog = await screen.findByRole("dialog", { name: "AI spend and limits settings" });
    const daily = await within(dialog).findByRole("textbox", { name: "Daily limit in dollars (optional)" });
    expect(daily).toHaveValue("");
    expect(daily).toHaveAttribute("readonly");
    expect(dialog.innerHTML).not.toMatch(/12\.5|75/);
    expect(
      within(dialog).queryByRole("checkbox", { name: "Set as default for new cards" }),
    ).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Show values" }));
    expect(within(dialog).getByRole("spinbutton", { name: "Daily limit in dollars (optional)" })).toHaveValue(
      12.5,
    );
    expect(
      within(dialog).getByRole("spinbutton", { name: "Limit for the last 7 days in dollars (optional)" }),
    ).toHaveValue(75);
  });
});

describe("ai spend: launched runs and loops, as parts of the totals", () => {
  // the server's own window starts (literal, as a server would send them), and launches at literal times
  const TODAY_SINCE = "2026-11-14T05:00:00Z";
  const WEEK_SINCE = "2026-11-08T05:00:00Z";
  const withSince = (body: AgentsUsage): AgentsUsage => ({
    ...body,
    windows: {
      ...body.windows,
      today: { ...body.windows.today, since: TODAY_SINCE },
      week: { ...body.windows.week, since: WEEK_SINCE },
    },
  });
  const launch = (n: number, startedAt: string, cost: number | null): LaunchItem =>
    launchItem({
      launch_id: `1b2c3d4e-0000-4000-8000-0000000000${String(n).padStart(2, "0")}`,
      started_at: startedAt,
      cost_usd: cost,
    });
  const launchedLine = (parts: HTMLElement) =>
    within(parts).findByText(
      (_, el) =>
        el?.tagName === "LI" &&
        el.textContent.startsWith("Launched agent runs: ") &&
        !el.textContent.includes("reading"),
    );

  it("the window starts are the server's, not the browser's", () => {
    expect(windowSince(withSince(NORMAL), "today")).toBe(Date.parse(TODAY_SINCE));
    expect(windowSince(withSince(NORMAL), "week")).toBe(Date.parse(WEEK_SINCE));
    const runs = [launch(1, "2026-11-14T04:59:59Z", 1), launch(2, "2026-11-14T05:00:00Z", 2)];
    expect(launchedSpend(runs, Date.parse(TODAY_SINCE))).toEqual({
      runs: 1,
      priced: 1,
      usd: 2,
      capped: false,
    });
  });

  it("runs started today and in the last 7 days, and the running loops' spend", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches: [
            launch(1, "2026-11-14T09:00:00Z", 1.25),
            launch(2, "2026-11-14T05:00:00Z", 0.75), // on the server's day boundary: today
            launch(3, "2026-11-10T12:00:00Z", 2),
            launch(4, "2026-11-08T04:00:00Z", 9), // before the server's 7-day start: left out
            { ...launch(5, "2026-11-14T10:00:00Z", 0.5), kind: "script" }, // a saved job or checks: no model
          ],
        }),
      }),
      ...loopsHandlers({ rows: FIXTURE_ROWS }),
    );
    renderCard(def, usage(withSince(NORMAL)), "off", { settings: LIMITS });
    const parts = screen.getByRole("list", { name: "Parts of the totals" });
    expect(await launchedLine(parts)).toHaveTextContent(
      "Launched agent runs: $2.00 started today (2 runs), $4.00 started in the last 7 days (3 runs).",
    );
    const live = loopSpend(FIXTURE_ROWS);
    const running = FIXTURE_ROWS.filter((r) => r.status !== "stopped");
    expect(live.loops).toBe(running.length);
    expect(
      await within(parts).findByText(
        (_, el) => el?.tagName === "LI" && el.textContent.startsWith("Running loops: $"),
      ),
    ).toHaveTextContent(
      `Running loops: $${live.usd.toFixed(2)} spent since they started (${String(running.length)} loops).`,
    );
    expect(screen.getByText(PARTS_NOTE)).toBeInTheDocument();
  });

  it("runs without a price: the sum is a floor, and says how many have none", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches: [
            launch(1, "2026-11-14T09:00:00Z", 1.25),
            launch(2, "2026-11-14T08:00:00Z", null),
            launch(3, "2026-11-10T12:00:00Z", 2),
          ],
        }),
      }),
    );
    renderCard(def, usage(withSince(NORMAL)), "off", { settings: {} });
    expect(await launchedLine(screen.getByRole("list", { name: "Parts of the totals" }))).toHaveTextContent(
      "Launched agent runs: at least $1.25 started today (2 runs, 1 without a price), at least $3.25 started in the last 7 days (3 runs, 1 without a price).",
    );
  });

  it("the newest 50 launches all inside the window: 'at least', and says it counted those only", async () => {
    const full = Array.from({ length: LAUNCHES_CAP }, (_, i) =>
      launch(i + 1, `2026-11-${String(10 + (i % 4)).padStart(2, "0")}T12:00:00Z`, 1),
    );
    server.use(...agentsHandlers({ launches: launchesBody({ launches: full }) }));
    renderCard(def, usage(withSince(NORMAL)), "off", { settings: {} });
    const text = (await launchedLine(screen.getByRole("list", { name: "Parts of the totals" }))).textContent;
    expect(text).toContain("at least $50.00 started in the last 7 days (at least 50 runs)");
    expect(text).toContain("Counted from the newest 50 launches only.");
    expect(text).toContain("$0.00 started today (0 runs)"); // today is not cut: the oldest launch is before it
  });

  it("the newest 50 launches, none an agent run: says so instead of 'none in 7 days'", async () => {
    const scripts = Array.from({ length: LAUNCHES_CAP }, (_, i) => ({
      ...launch(i + 1, "2026-11-12T12:00:00Z", null),
      kind: "script" as const,
    }));
    server.use(...agentsHandlers({ launches: launchesBody({ launches: scripts }) }));
    renderCard(def, usage(withSince(NORMAL)), "off", { settings: {} });
    expect(
      await screen.findByText("No launched agent runs among the newest 50 launches."),
    ).toBeInTheDocument();
  });

  it("at privacy full the parts' amounts are hidden too", async () => {
    server.use(
      ...agentsHandlers({ launches: launchesBody({ launches: [launch(1, "2026-11-14T09:00:00Z", 1.25)] }) }),
      ...loopsHandlers({ rows: FIXTURE_ROWS }),
    );
    renderCard(def, usage(withSince(maskedBody())), "full", { settings: {} });
    await screen.findByText(
      (_, el) =>
        el?.tagName === "LI" &&
        el.textContent.startsWith("Launched agent runs: ") &&
        !el.textContent.includes("reading"),
    );
    await screen.findByText((_, el) => el?.tagName === "LI" && el.textContent.startsWith("Running loops: "));
    expect(privateLeaks(["$1.25", "1.25", `$${loopSpend(FIXTURE_ROWS).usd.toFixed(2)}`])).toEqual([]);
  });

  it("no launches and no loops: plain sentences; a failed read says so", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/loops`, ({ request }) =>
        signedJson(request, { detail: { error: "not found", message: "no route" } }, 404),
      ),
    );
    renderCard(def, usage(NORMAL), "off", { settings: {} });
    expect(await screen.findByText("No launched agent runs in the last 7 days.")).toBeInTheDocument();
    expect(await screen.findByText("Loops: not available right now.")).toBeInTheDocument();
  });

  it("only stopped loops: none running", async () => {
    server.use(...loopsHandlers({ rows: FIXTURE_ROWS.filter((r) => r.status === "stopped") }));
    renderCard(def, usage(NORMAL), "off", { settings: {} });
    expect(await screen.findByText("No loop is running.")).toBeInTheDocument();
  });

  it("the launches failing: one plain line", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, { detail: { error: "collector down", message: "down" } }, 503),
      ),
    );
    renderCard(def, usage(NORMAL), "off", { settings: {} });
    await waitFor(() => {
      expect(screen.getByText("Launched agent runs: not available right now.")).toBeInTheDocument();
    });
  });
});

describe("ai spend: the sums and the words", () => {
  it("sums every kind; partly priced is a floor; nothing priced is null; no usage is $0", () => {
    expect(windowSpend(NORMAL, "today")).toEqual({ usd: 8.4, complete: true, masked: false });
    expect(windowSpend(spendBody(4, 8, false), "week")).toMatchObject({ usd: 8, complete: false });
    expect(windowSpend(spendBody(null, null), "today")).toMatchObject({ usd: null, complete: false });
    expect(windowSpend(usageBody(), "today")).toEqual({ usd: 0, complete: true, masked: false });
    expect(windowSpend(maskedBody(), "today")).toMatchObject({ usd: null, masked: true });
  });

  it("the state: close from 80% of the limit, over from the limit itself", () => {
    const s = (usd: number | null): Spend => ({ usd, complete: true, masked: false });
    expect(limitState(s(7.99), 10)).toBe("under");
    expect(limitState(s(8), 10)).toBe("close");
    expect(limitState(s(9.99), 10)).toBe("close");
    expect(limitState(s(10), 10)).toBe("over");
    expect(limitState(s(null), 10)).toBe("unknown");
  });

  it("a limit's text: whole dollars plain, cents kept", () => {
    expect(limitText(10)).toBe("$10");
    expect(limitText(1500)).toBe("$1,500");
    expect(limitText(12.5)).toBe("$12.50");
  });

  it("the settings: both limits optional, positive, at most $100,000", () => {
    expect(aiSpendSettingsSchema.parse(undefined)).toEqual({});
    expect(aiSpendSettingsSchema.parse({ daily: 10 })).toEqual({ daily: 10 });
    expect(aiSpendSettingsSchema.safeParse({ daily: 0 }).success).toBe(false);
    expect(aiSpendSettingsSchema.safeParse({ weekly: -1 }).success).toBe(false);
    expect(aiSpendSettingsSchema.safeParse({ weekly: 100_001 }).success).toBe(false);
  });

  it("the description says the limits are saved with the card", () => {
    expect(def.description).toMatch(/limits saved with this card/);
  });
});
