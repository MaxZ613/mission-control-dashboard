import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { useSettings } from "@/settings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { AGENTS_BASE, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { TimelineBody, TimelineSection } from "./TimelineSection";
import {
  answer,
  EMPTY,
  loop,
  noon,
  REALISTIC,
  REALISTIC_HEAVY,
  REALISTIC_NOW_MS,
  REPO_A,
  timelineHandlers,
  version,
  vid,
} from "./testing";

// U3 review 2: the realistic answer's "now" is fixed in UTC and months are the viewer's own, so its month figures are
// pinned to one zone (Vitest runs each file in its own process; the tidy cases use local times and hold in any zone).
process.env.TZ = "America/New_York";

/*
 * Stage 5.2 U3: the card. Summary level: the meter, one line per loop, the per-day list with each loop folded to its
 * active line; detail level: a loop opened with "All events"; glance level: the card's one line, open or closed.
 */

const CAL = "h:c0ffee00c0ffee01";
const PIPE = "h:c0ffee00c0ffee02";
const GOAL = "Schedules your day to match your calendar";

function body(data = REALISTIC, privacy: "off" | "semi" | "full" = "off") {
  return render(<TimelineBody data={data} privacy={privacy} nowMs={REALISTIC_NOW_MS} />);
}

const events = (kind: string, repo?: string) =>
  document.querySelectorAll(
    `[data-day] li[data-event="${kind}"]${repo === undefined ? "" : `[data-loop="${repo}"]`}`,
  ); // in the per-day list (the undated fold apart)

describe("the timeline body (realistic answer)", () => {
  it("summary: the meter under budget, the approvals with the per-approved figure, the wait line", () => {
    body();
    const meter = screen.getByRole("region", { name: "Spend this month" });
    expect(meter.getAttribute("data-budget")).toBe("ok");
    expect(within(meter).getByRole("meter").getAttribute("aria-valuenow")).toBe("1");
    expect(meter.querySelector("[data-budget-line]")?.textContent).toBe(
      "$8.00 of the $500.00 monthly budget (1%)",
    );
    expect(meter.querySelector("[data-per-approved]")?.textContent).toBe(
      "2 approved · $4.00 per approved improvement this month",
    );
    expect(meter.querySelector("[data-wait]")?.textContent).toBe(
      "How long agents waited for you: not measured yet",
    );
    // the open card does not repeat the glance line (the meter and this line say it)
    expect(document.querySelector("[data-timeline-glance]")).toBeNull();
  });

  it("past 80 %, the meter warns", () => {
    body(REALISTIC_HEAVY);
    const meter = screen.getByRole("region", { name: "Spend this month" });
    expect(meter.getAttribute("data-budget")).toBe("warn");
    expect(meter.querySelector("[data-budget-line]")?.textContent).toBe(
      "$438.00 of the $500.00 monthly budget (87%): getting close to it",
    );
  });

  it("folded: each loop shows its active line and stops; the rest is one counted line per loop and day", () => {
    body();
    expect(events("version")).toHaveLength(0);
    expect(events("approval")).toHaveLength(0);
    expect(events("go_live", CAL).length + events("revert", CAL).length).toBeGreaterThan(0);
    const hidden = [...events("hidden", CAL)].map((li) => li.textContent);
    expect(hidden.some((t) => /new versions?/.test(t))).toBe(true);
  });

  it("detail: All events opens one loop's every event in the days, and folds back", async () => {
    const user = userEvent.setup();
    body();
    const row = screen
      .getByRole("list", { name: "Loops on the timeline" })
      .querySelector(`[data-loop="${CAL}"]`);
    const open = within(row as HTMLElement).getByRole("button", { name: /^All events \(\d+\)$/ });
    expect(open.getAttribute("aria-expanded")).toBe("false");
    await user.click(open);
    // the days shown at first (10) hold calendar's newest versions; the pipeline loop stays folded
    expect(events("version", CAL).length).toBeGreaterThan(0);
    expect(events("version", PIPE)).toHaveLength(0);
    expect(events("hidden", CAL)).toHaveLength(0);
    expect(
      [...events("version", CAL)].some((li) =>
        li.textContent.endsWith("calendar version 14 proposed · $0.48"),
      ),
    ).toBe(true);
    const fold = within(row as HTMLElement).getByRole("button", { name: "Fewer events" });
    expect(fold.getAttribute("aria-expanded")).toBe("true");
    await user.click(fold);
    expect(events("version", CAL)).toHaveLength(0);
  });

  it("shows ten days at first, then older days on request", async () => {
    const user = userEvent.setup();
    body();
    const days = screen.getByRole("list", { name: "Days" });
    expect(
      within(days)
        .getAllByRole("listitem")
        .filter((li) => li.hasAttribute("data-day")),
    ).toHaveLength(10);
    await user.click(screen.getByRole("button", { name: /^Show older days \(\d+\)$/ }));
    expect(
      within(days)
        .getAllByRole("listitem")
        .filter((li) => li.hasAttribute("data-day")).length,
    ).toBeGreaterThan(10);
    // the history-only repo's migrated version has no time: listed apart, counted
    expect(document.querySelector("[data-undated] summary")?.textContent).toBe("Not dated: 1 event");
  });

  it("names loops by privacy: the goal at off only, the label at semi and full", () => {
    const { unmount } = body(REALISTIC, "off");
    expect(document.body.textContent).toContain(GOAL);
    unmount();
    body(REALISTIC, "semi"); // the realistic answer is the privacy-off one: the page still never shows its goal
    expect(document.body.textContent).not.toContain(GOAL);
    expect(document.body.textContent).toContain("calendar");
  });

  it("at full: no goal and no repo name", () => {
    body(REALISTIC, "full");
    expect(document.body.textContent).not.toContain(GOAL);
    expect(document.body.textContent).not.toContain("mc-loop-");
    expect(document.body.textContent).toContain("An unnamed loop (0a1b2c3d)");
  });
});

describe("the timeline body (tidy)", () => {
  it("a day with only a cost-less version shows no day spend, and the loop line no spend", () => {
    const now = new Date(2026, 11, 18, 9).getTime();
    render(
      <TimelineBody
        data={answer([loop({ versions: [version(1, noon(2026, 12, 10), null)] })])}
        privacy="off"
        nowMs={now}
      />,
    );
    expect(document.querySelector("[data-day-spend]")).toBeNull();
    expect(document.body.textContent).not.toContain("$0.00 spent");
    expect(document.querySelector("[data-loop-line]")?.textContent).toBe("no version live · none approved");
  });

  it("notes a truncated or incomplete history, and an unreadable one", () => {
    render(
      <TimelineBody
        data={answer([loop({ versions_truncated: 120, history_incomplete: true, readable: false })])}
        privacy="semi"
        nowMs={REALISTIC_NOW_MS}
      />,
    );
    expect(document.querySelector("[data-loop-line]")?.textContent).toBe(
      "no version live · none approved · its history could not be read · history incomplete · 120 older versions not shown",
    );
  });

  it("lists events with no time apart, counted", () => {
    render(
      <TimelineBody
        data={answer([loop({ versions: [version(1, null, 0.5), version(2, null, null)] })])}
        privacy="semi"
        nowMs={REALISTIC_NOW_MS}
      />,
    );
    expect(document.querySelector("[data-undated] summary")?.textContent).toBe("Not dated: 2 events");
    expect([...document.querySelectorAll("[data-undated] li")].map((li) => li.textContent)).toEqual([
      "calendar version 1 proposed · $0.50",
      "calendar version 2 proposed",
    ]);
  });

  it("an empty timeline says so; a served wait median is shown", () => {
    render(<TimelineBody data={EMPTY} privacy="off" nowMs={REALISTIC_NOW_MS} waitMedianS={190} />);
    expect(screen.getByText("No loop has a history yet.")).toBeInTheDocument();
    expect(document.querySelector("[data-wait]")?.textContent).toBe(
      "Agents waited a median 3 min for you this week",
    );
  });

  it("today and yesterday by name", () => {
    const now = new Date(2026, 11, 18, 18).getTime();
    render(
      <TimelineBody
        data={answer([
          loop({
            active_line: [
              { id: vid(1), number: 1, at: noon(2026, 12, 18) },
              { id: vid(2), number: 2, at: noon(2026, 12, 17) },
              { id: vid(3), number: 3, at: noon(2025, 12, 17) },
            ],
          }),
        ])}
        privacy="off"
        nowMs={now}
      />,
    );
    const names = [...document.querySelectorAll("[data-day] > div > span:first-child")].map(
      (s) => s.textContent,
    );
    expect(names).toEqual(["Today", "Yesterday", "Wed 17 Dec 2025"]);
  });
});

describe("the card on the page", () => {
  beforeEach(() => {
    resetStores();
    mockApi();
  });

  it("is closed at first with its glance line, asks at the viewer's privacy, and opens to the summary", async () => {
    const asked: Record<string, unknown>[] = [];
    const at = Date.now() / 1000 - 60;
    server.use(
      ...timelineHandlers(
        answer(
          [
            loop({
              versions: [version(1, at, 2.5)],
              approvals: [{ id: vid(1), number: 1, run_id: "run-1", at }],
            }),
          ],
          [{ repo: REPO_A, run_id: "run-1", usd: 3, at }],
        ),
        (b) => asked.push(b),
      ),
    );
    useSettings.setState({ privacy: "semi" });
    renderApp(<TimelineSection />);
    const toggle = screen.getByRole("button", { name: "Timeline" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    await waitFor(() => {
      expect(document.querySelector("[data-timeline-glance]")?.textContent).toBe(
        "This month: 1 approved, $3.00 spent",
      );
    });
    expect(asked[0]).toEqual({ privacy: "semi" });
    await userEvent.setup().click(toggle);
    expect(screen.getByRole("region", { name: "Spend this month" })).toBeInTheDocument();
    expect(screen.getByText("1 approved · $3.00 per approved improvement this month")).toBeInTheDocument();
    expect(document.querySelector("[data-timeline-glance]")).toBeNull();
    await userEvent.setup().click(toggle); // closed again: the glance line is back
    expect(document.querySelector("[data-timeline-glance]")?.textContent).toBe(
      "This month: 1 approved, $3.00 spent",
    );
  });

  it("says when the timeline could not be read", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/loops/timeline`, ({ request }) =>
        signedJson(
          request,
          { detail: { message: "the collector is not running", error: "unavailable" } },
          503,
        ),
      ),
    );
    renderApp(<TimelineSection />);
    await userEvent.setup().click(screen.getByRole("button", { name: "Timeline" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/./);
  });
});
