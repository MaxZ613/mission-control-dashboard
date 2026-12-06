import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import type { AgentsAttention, SnoozedItem } from "@/api/agents";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import {
  AGENTS_BASE,
  attentionBody,
  attentionItem,
  signedJson,
  stuckItem,
  yourTurnItem,
} from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import def from "@/widgets/agents-attention";
import { renderWidget } from "@/widgets/test-utils";
import { HOLD_ALL_LABEL, NotificationsSettings } from "./NotificationsSettings";
import { FocusControl } from "./QuietControls";
import { recordingNotifier } from "./notifier";
import { clockText } from "./quiet";

/* 5.2 SN and FO: the app's buttons. Each sends one signed settings change (the collector applies its rules) and reads
 * the answers again; what they show comes from the attention answer. */

const ASK = "11111111-1111-4111-8111-111111111111";
const DONE = "22222222-2222-4222-8222-222222222222";
const STUCK = "33333333-3333-4333-8333-333333333333";
const UNTIL = "2026-11-30T14:05:00.000Z";

let sent: unknown[] = [];
let answer: AgentsAttention = attentionBody([]);

function snoozed(runId: string, level: "needs" | "turn" = "needs"): SnoozedItem {
  return {
    run_id: runId,
    group_key: runId,
    kind: "claude-code",
    model: null,
    project: "Vega",
    project_masked: false,
    project_hash: null,
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    level,
    snoozed_at: "2026-11-30T13:50:00.000Z",
    until: UNTIL,
  };
}

beforeEach(() => {
  sent = [];
  answer = attentionBody([]);
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      sent.push(await request.clone().json());
      return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 });
    }),
    http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)),
  );
});

const rows = (name: string) => within(screen.getByRole("list", { name })).getAllByRole("listitem");

describe("SN: Snooze on every row of the attention card", () => {
  const data = attentionBody([attentionItem({ run_id: ASK, project: "Orion" })], {
    stuck: [stuckItem({ run_id: STUCK })],
    your_turn: [yourTurnItem({ run_id: DONE })],
  });

  it("each row has Snooze, described by its own row's names", () => {
    renderWidget(def, { state: "ok", data });
    for (const list of [
      "Needs attention, oldest first",
      "May be stuck, longest first",
      "Your turn, newest first",
    ]) {
      const [row] = rows(list);
      const button = within(row as HTMLElement).getByRole("button", { name: "Snooze" });
      expect(button.getAttribute("aria-describedby")).toBeTruthy();
      const names = document.getElementById(button.getAttribute("aria-describedby") ?? "");
      expect(row?.contains(names)).toBe(true);
    }
  });

  it("Snooze opens its two lengths in place, focuses the first, and sends the run with the length chosen", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data });
    const [row] = rows("Needs attention, oldest first");
    await user.click(within(row as HTMLElement).getByRole("button", { name: "Snooze" }));
    const group = within(row as HTMLElement).getByRole("group", { name: "Snooze for" });
    const first = within(group).getByRole("button", { name: "15 min" });
    expect(first).toHaveFocus();
    await user.click(within(group).getByRole("button", { name: "1 h" }));
    await waitFor(() => {
      expect(sent).toEqual([{ snooze: ASK, minutes: 60 }]);
    });
  });

  it("Cancel closes the lengths and gives the focus back to Snooze, sending nothing", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data });
    const [row] = rows("Your turn, newest first");
    await user.click(within(row as HTMLElement).getByRole("button", { name: "Snooze" }));
    await user.click(within(row as HTMLElement).getByRole("button", { name: "Cancel" }));
    expect(within(row as HTMLElement).getByRole("button", { name: "Snooze" })).toHaveFocus();
    expect(sent).toEqual([]);
  });

  it("Escape closes the lengths as Cancel does", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data });
    const [row] = rows("May be stuck, longest first");
    await user.click(within(row as HTMLElement).getByRole("button", { name: "Snooze" }));
    await user.keyboard("{Escape}");
    expect(within(row as HTMLElement).queryByRole("group", { name: "Snooze for" })).toBeNull();
    expect(within(row as HTMLElement).getByRole("button", { name: "Snooze" })).toHaveFocus();
    expect(sent).toEqual([]);
  });

  it("a refusal says why in plain words", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(
          request,
          { detail: { error: "unknown run", message: "that run is not on the board" } },
          400,
        ),
      ),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data });
    const [row] = rows("May be stuck, longest first");
    await user.click(within(row as HTMLElement).getByRole("button", { name: "Snooze" }));
    await user.click(within(row as HTMLElement).getByRole("button", { name: "15 min" }));
    expect(await within(row as HTMLElement).findByRole("alert")).toHaveTextContent(
      "This row is no longer on the list, so there is nothing to snooze.",
    );
  });
});

describe("SN: the Snoozed fold", () => {
  it("is not there when nothing is snoozed", () => {
    renderWidget(def, { state: "ok", data: attentionBody([attentionItem()]) });
    expect(screen.queryByRole("button", { name: /Snoozed/ })).not.toBeInTheDocument();
  });

  it("lists each snoozed row with when it comes back, even when the lists are all clear, and Wake now undoes it", async () => {
    const user = userEvent.setup();
    renderWidget(def, {
      state: "ok",
      data: attentionBody([], { snoozed: [snoozed(ASK), snoozed(DONE, "turn")] }),
    });
    expect(screen.getByText("All clear: nothing needs you")).toBeInTheDocument();
    const toggle = screen.getByRole("button", { name: "Snoozed (2)" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    const listed = rows("Snoozed rows");
    expect(listed).toHaveLength(2);
    expect(listed[0]).toHaveTextContent(`back at ${clockText(UNTIL)}`);
    expect(listed[0]).toHaveTextContent("Needs you");
    expect(listed[1]).toHaveTextContent("Your turn");
    await user.click(within(listed[1] as HTMLElement).getByRole("button", { name: "Wake now" }));
    await waitFor(() => {
      expect(sent).toEqual([{ wake: DONE }]);
    });
    await waitFor(() => {
      expect(toggle).toHaveFocus(); // (its row goes away: the focus stays on the fold, not the page body)
    });
  });

  it("names a snoozed row as the lists would, masked at privacy full", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: attentionBody([], { snoozed: [snoozed(ASK)] }) }, "full");
    await user.click(screen.getByRole("button", { name: "Snoozed (1)" }));
    expect(rows("Snoozed rows")[0]).not.toHaveTextContent("Vega");
  });
});

describe("FO: the focus switch", () => {
  it("Escape closes the three lengths, sending nothing", async () => {
    const user = userEvent.setup();
    renderWithData(<FocusControl place="header" />);
    await user.click(screen.getByRole("button", { name: "Focus mode" }));
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("group", { name: "Focus for" })).toBeNull();
    expect(screen.getByRole("button", { name: "Focus mode" })).toHaveFocus();
    expect(sent).toEqual([]);
  });

  it("off: Focus mode opens the three lengths; a choice turns focus on for it", async () => {
    const user = userEvent.setup();
    renderWithData(<FocusControl place="header" />);
    await user.click(screen.getByRole("button", { name: "Focus mode" }));
    const group = screen.getByRole("group", { name: "Focus for" });
    expect(within(group).getByRole("button", { name: "30 min" })).toHaveFocus();
    expect(
      within(group)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["30 min", "1 h", "Until I turn it off", "Cancel"]);
    await user.click(within(group).getByRole("button", { name: "Until I turn it off" }));
    await waitFor(() => {
      expect(sent).toEqual([{ focus: "on", minutes: null }]);
    });
  });

  it("on: says until when, and Turn off focus ends it", async () => {
    answer = attentionBody([], {
      hold: { since: "2026-11-30T13:00:00.000Z", until: "2099-01-01T14:05:00.000Z" },
    });
    const user = userEvent.setup();
    renderWithData(<FocusControl place="header" />);
    expect(await screen.findByRole("status")).toHaveTextContent(
      `Focus on until ${clockText("2099-01-01T14:05:00.000Z")}`,
    );
    await user.click(screen.getByRole("button", { name: "Turn off focus" }));
    await waitFor(() => {
      expect(sent).toEqual([{ focus: "off" }]);
    });
  });

  it("on until turned off says so", async () => {
    answer = attentionBody([], { hold: { since: "2026-11-30T13:00:00.000Z", until: null } });
    renderWithData(<FocusControl place="header" />);
    expect(await screen.findByRole("status")).toHaveTextContent("Focus on until you turn it off");
  });

  it("Settings → Notifications has the same switch and Hold everything, which is saved in the collector", async () => {
    answer = attentionBody([], { hold_all: false });
    const user = userEvent.setup();
    const notifier = recordingNotifier({ shown: [], click: () => undefined, permission: "granted" });
    renderWithData(<NotificationsSettings notifier={notifier} />);
    expect(screen.getByRole("button", { name: "Turn focus on" })).toBeInTheDocument();
    const hold = screen.getByRole("switch", { name: HOLD_ALL_LABEL });
    expect(hold).not.toBeChecked();
    await user.click(hold);
    await waitFor(() => {
      expect(sent).toEqual([{ focus_hold_all: true }]);
    });
    expect(useSettings.getState().notifications).toEqual(DEFAULT_SETTINGS.notifications); // never the app's settings
  });
});
