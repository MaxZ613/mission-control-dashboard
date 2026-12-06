import { createHash } from "node:crypto";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Prepared, PreparedSettings } from "@/api/agents";
import { HelloStep } from "@/loops/HelloStep";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { AGENTS_BASE, LAUNCH_ID, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { LaunchDialog } from "./LaunchDialog";
import { SettingsHelloDialog } from "./SettingsHelloDialog";
import { AGENT_REQUEST_TEXT, REAL_PROFILE_CHIP_TEXT } from "./summarySections";
import {
  DECISION_SUMMARY,
  JOB_REQUEST_SUMMARY,
  JOB_SUMMARY,
  LOOP_SUMMARY,
  REQUEST_SUMMARY,
  RESTART_SUMMARY,
  SCRIPT_SUMMARY,
  SETTINGS_CALLOUT_SUMMARY,
  SETTINGS_HAND_EDIT_SUMMARY,
  SETTINGS_SUMMARY,
  TASK_SUMMARY,
} from "./summaryFixtures";
import { SummaryView } from "./SummaryView";

/* wi-i: the headline over the summary, the "Full summary" disclosure, and what Hello signs (the string as sent). */

const NONCE = "d".repeat(32);
const sha = (text: string) => createHash("sha256").update(text, "utf8").digest("hex");

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

/** Records every message the signer is asked to sign, decoded, with its purpose. */
function recordSigner(): { purpose: string; message: string }[] {
  const signed: { purpose: string; message: string }[] = [];
  setPresenceSigner(
    signerWith((purpose, message) => {
      signed.push({ purpose, message: new TextDecoder().decode(message) });
      return Promise.resolve("c2lnbmF0dXJl");
    }),
  );
  return signed;
}

function route(path: string, body: unknown): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/launch/${path}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()));
      return signedJson(request, body);
    }),
  );
  return bodies;
}

const prepared = (summary: string, may = false): Prepared => ({
  ok: true,
  launch_id: LAUNCH_ID,
  nonce: NONCE,
  summary,
  summary_sha256: sha(summary),
  expires_in_s: 300,
  may_run_commands: may,
  presence: true,
});

const toggle = () => screen.getByRole("button", { name: /^Full summary/ });

beforeEach(() => {
  resetStores();
  mockApi();
});

afterEach(() => {
  setPresenceSigner(null);
});

describe("the headline", () => {
  it("shows what runs, the brief, where and the model, and a chip per callout with its full words", () => {
    render(<SummaryView summary={TASK_SUMMARY} mayRunCommands label="Launch summary" />);
    const headline = document.querySelector("[data-summary-headline]");
    if (!(headline instanceof HTMLElement)) throw new Error("no headline");
    expect(within(headline).getByText("What runs").nextElementSibling).toHaveTextContent("Implementer");
    expect(within(headline).getByText("Brief").nextElementSibling).toHaveTextContent("docs/briefs/b1.md");
    expect(within(headline).getByText("Where").nextElementSibling).toHaveTextContent(
      "Orion · mc/implementer-1b2c3d4e (a new worktree)",
    );
    expect(within(headline).getByText("Model").nextElementSibling).toHaveTextContent(
      "opus · acceptEdits mode",
    );
    const chips = within(headline).getByRole("list", { name: "Worth a second look" });
    expect(within(chips).getAllByRole("listitem")).toHaveLength(1);
    // the short words show; the full words are the chip's (visually hidden) text, read by a screen reader
    // C9 U-17: a plain answer, not the label said twice
    const chip = within(chips).getByText("May run commands: yes").closest("li");
    expect(chip).toHaveAttribute("data-callout", "commands");
    expect(chip).not.toHaveAttribute("aria-label");
    expect(within(chips).getByText("May run commands")).toHaveAttribute("aria-hidden", "true");
    expect(within(chips).getByText("May run commands")).toBeVisible();
  });

  it("wi-i2: a job's What it does line leads the headline and shows while the full summary is folded", () => {
    render(<SummaryView summary={JOB_SUMMARY} mayRunCommands label="Launch summary" />);
    const headline = document.querySelector("[data-summary-headline]");
    if (!(headline instanceof HTMLElement)) throw new Error("no headline");
    const about = within(headline).getByText("What it does");
    expect(about.nextElementSibling).toHaveTextContent(
      /^Watches the running dashboard and collector .* starts no agent\.$/,
    );
    expect(about).toBeVisible();
    expect(headline.querySelector("[data-headline-field]")).toHaveAttribute("data-headline-field", "about");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(document.querySelector("[data-launch-summary]")).not.toBeVisible(); // folded, and still in the headline
  });

  it("wi-i2: in an agent's request for a job, the warning leads and What it does comes after it", () => {
    render(<SummaryView summary={JOB_REQUEST_SUMMARY} mayRunCommands label="Launch summary" />);
    const headline = document.querySelector("[data-summary-headline]");
    expect(headline?.firstElementChild).toBe(screen.getByText(AGENT_REQUEST_TEXT));
    const first = headline?.querySelector("[data-headline-field]");
    expect(first).toHaveAttribute("data-headline-field", "about");
    expect(first).toBeVisible();
  });

  it("a job's real profile is a chip and part of the model line", () => {
    render(<SummaryView summary={JOB_SUMMARY} mayRunCommands label="Launch summary" />);
    expect(screen.getByText("Model and profile").nextElementSibling).toHaveTextContent(
      "No model (a saved job) · real profile",
    );
    const chips = screen.getByRole("list", { name: "Worth a second look" });
    expect(
      within(chips)
        .getAllByRole("listitem")
        .map((li) => li.getAttribute("data-callout")),
    ).toEqual(["commands", "real-profile"]);
    expect(within(chips).getByText(REAL_PROFILE_CHIP_TEXT).closest("li")).toBe(
      within(chips).getByText("Real profile").closest("li"),
    );
  });

  it("the agent's request leads in full, its own section stays open, and the callouts list shows only once", () => {
    render(<SummaryView summary={REQUEST_SUMMARY} label="Launch summary" />);
    const lead = screen.getByText(AGENT_REQUEST_TEXT);
    expect(lead).toHaveAttribute("data-callout", "agent-request");
    expect(lead).toBeVisible();
    const headline = document.querySelector("[data-summary-headline]");
    expect(headline?.firstElementChild).toBe(lead); // the first, most prominent item
    expect(screen.getAllByRole("list", { name: "Worth a second look" })).toHaveLength(1);
    // review R2: an agent's request never collapses (its params, commands and parent launch are its choices too); its
    // own section stays first, above the rest
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    expect(screen.getByRole("region", { name: "Launch summary" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Launch summary" })).toHaveTextContent("Params");
    expect(screen.getByRole("heading", { name: "Requested by an agent" })).toBeVisible();
    expect(screen.getByText("| # Demo brief: do the thing")).toBeVisible(); // (the matcher trims the "  ")
    expect(screen.getByText("Brief blob")).toBeVisible();
    expect(document.querySelectorAll("[data-summary-section=request]")).toHaveLength(1); // not again inside
  });

  it("a summary with nothing to headline has no headline and no disclosure: the sections show open", () => {
    render(<SummaryView summary={SETTINGS_SUMMARY} label="Settings change summary" />);
    expect(document.querySelector("[data-summary-headline]")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    expect(screen.queryByRole("list", { name: "Worth a second look" })).toBeNull();
    const region = screen.getByRole("region", { name: "Settings change summary" });
    expect(region).toBeVisible();
    expect(region).toHaveTextContent("allow launch requests");
  });

  it("a short summary with a headline of chips stays open: its digest is read, not behind a click (review R3)", () => {
    render(<SummaryView summary={SETTINGS_CALLOUT_SUMMARY} label="Settings change summary" />);
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    expect(screen.getByRole("region", { name: "Settings change summary" })).toHaveTextContent(
      `Settings digest${"f".repeat(64)}`,
    );
    expect(document.querySelector("dl")).toBeNull();
    expect(
      screen.getByText("A launch repo here was not in the last approved settings.").closest("li"),
    ).toHaveAttribute("data-callout", "unapproved-repo");
    expect(screen.getByRole("listitem")).toBeVisible();
  });
});

describe("the Full summary disclosure", () => {
  it("starts collapsed with a headline, every callout visible; it opens to the labelled, focusable region", async () => {
    const user = userEvent.setup();
    render(<SummaryView summary={TASK_SUMMARY} mayRunCommands label="Launch summary" />);
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Launch summary" })).toBeNull();
    const hidden = document.querySelector("[data-launch-summary]");
    if (!(hidden instanceof HTMLElement)) throw new Error("no summary region");
    expect(hidden).toHaveAttribute("aria-label", "Launch summary");
    expect(hidden).not.toBeVisible();
    expect(toggle()).toHaveAttribute("aria-controls", hidden.id);
    for (const chip of screen.getAllByRole("listitem")) expect(chip).toBeVisible();
    // the count is every line of the collapsed sections (here: all of them)
    expect(toggle()).toHaveAccessibleName(`Full summary (${String(TASK_SUMMARY.split("\n").length)} lines)`);

    await user.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    const region = screen.getByRole("region", { name: "Launch summary" });
    expect(region).toBeVisible();
    expect(region).toHaveAttribute("tabindex", "0");
    expect(within(region).getByRole("heading", { name: "What runs" })).toBeVisible();
    await user.click(toggle());
    expect(screen.queryByRole("region", { name: "Launch summary" })).toBeNull();
  });

  it("toggles from the keyboard: Tab to it, Enter opens, Space closes; the open region takes the focus next", async () => {
    const user = userEvent.setup();
    render(<SummaryView summary={RESTART_SUMMARY} label="Launch summary" />);
    await user.tab();
    expect(toggle()).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    await user.tab();
    expect(screen.getByRole("region", { name: "Launch summary" })).toHaveFocus();
    await user.tab({ shift: true });
    await user.keyboard(" ");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    await user.tab();
    expect(document.body).toHaveFocus(); // the collapsed region is out of the tab order
  });

  it("a loop decision stays open, its decision and commit in view, with no What runs (review R1)", () => {
    render(<SummaryView summary={DECISION_SUMMARY} label="Decision summary" />);
    const headline = document.querySelector("[data-summary-headline]");
    if (!(headline instanceof HTMLElement)) throw new Error("no headline");
    expect(within(headline).getByText("Decision").nextElementSibling).toHaveTextContent("approve version 3");
    expect(within(headline).queryByText("What runs")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    expect(screen.getByRole("region", { name: "Decision summary" })).toHaveTextContent("b".repeat(40));
    // C9: the live unseen-looks line, with the card-time count beside it
    expect(screen.getByRole("region", { name: "Decision summary" })).toHaveTextContent(
      "scored 3 times under this grader pin (2 times when this card was made)",
    );
  });

  it("a real loop launch is long and still shows every line, open (second review R-I-1)", () => {
    render(<SummaryView summary={LOOP_SUMMARY} label="Loop launch summary" />);
    expect(document.querySelector("[data-summary-headline]")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    const region = screen.getByRole("region", { name: "Loop launch summary" });
    expect(region).toBeVisible();
    for (const words of [
      "cost cap $8.00; time limit 4 h",
      "score version 1 once on the practice days, 3 times on the check days (to measure the noise)",
      "setup about $0.65; each try at most about $0.71",
      "immutable/eval.py",
      "It runs no agent-written code",
      "Technical:",
      "Writer rules",
      "Templates",
    ])
      expect(region).toHaveTextContent(words);
  });

  it("a settings hand edit with six repos shows every line, open (second review R-I-1)", () => {
    render(<SummaryView summary={SETTINGS_HAND_EDIT_SUMMARY} label="Settings change summary" />);
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    const region = screen.getByRole("region", { name: "Settings change summary" });
    expect(region).toBeVisible();
    for (const words of [
      "approve the current settings",
      "off -> on",
      "HEAD -> refs/heads/v2-frontend",
      "Nova",
    ])
      expect(region).toHaveTextContent(words);
  });

  it("a new summary without a headline is never left hidden (review R5)", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<SummaryView summary={TASK_SUMMARY} label="Launch summary" />);
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    rerender(<SummaryView summary={SETTINGS_SUMMARY} label="Launch summary" />);
    expect(screen.getByRole("region", { name: "Launch summary" })).toBeVisible();
    rerender(<SummaryView summary={TASK_SUMMARY} label="Launch summary" />);
    await user.click(toggle());
    expect(screen.getByRole("region", { name: "Launch summary" })).toBeVisible();
  });
});

/** The disclosure as the dialog shows it: collapsed for a long summary, no toggle at all for one that stays open. */
function expectDisclosure(within_: HTMLElement, collapsed: boolean) {
  const button = within(within_).queryByRole("button", { name: /^Full summary/ });
  if (collapsed) expect(button).toHaveAttribute("aria-expanded", "false");
  else expect(button).toBeNull();
}

describe("Hello signs the summary string as the collector sent it, headline shown and the disclosure collapsed", () => {
  it.each([
    ["a task launch", TASK_SUMMARY, true, true],
    ["a saved job", JOB_SUMMARY, true, true],
    ["the collector restart", RESTART_SUMMARY, true, true],
    ["a launch request (never collapsed)", REQUEST_SUMMARY, false, false],
    // wi-i2: the About line is part of the signed string (in the fixture, so in its sha)
    ["the stage-end checks", SCRIPT_SUMMARY, true, true],
    ["an agent's request for a job (never collapsed)", JOB_REQUEST_SUMMARY, true, false],
  ])(
    "%s: LaunchDialog signs launch_id NUL nonce NUL sha256(the summary), byte for byte",
    async (_k, summary, may, collapsed) => {
      const committed = route("commit", { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null });
      const signed = recordSigner();
      const user = userEvent.setup();
      renderApp(
        <LaunchDialog
          title="Approve?"
          prepared={prepared(summary, may)}
          presence
          onClose={() => undefined}
          onStarted={() => undefined}
        />,
      );
      const dialog = await screen.findByRole("dialog", { name: "Approve?" });
      expect(dialog.querySelector("[data-summary-headline]")).not.toBeNull();
      expectDisclosure(dialog, collapsed);
      await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
      await waitFor(() => {
        expect(committed).toHaveLength(1);
      });
      expect(signed).toEqual([
        { purpose: "mc-launch-v1", message: `${LAUNCH_ID}\0${NONCE}\0${sha(summary)}` },
      ]);
    },
  );

  it.each([
    ["a loop launch", LOOP_SUMMARY, false],
    ["a loop decision (PromotionCard)", DECISION_SUMMARY, false],
    ["a long summary", TASK_SUMMARY, true],
  ])("%s: HelloStep signs id NUL nonce NUL sha256(the summary)", async (_k, summary, collapsed) => {
    const signed = recordSigner();
    const commits: string[][] = [];
    const user = userEvent.setup();
    render(
      <HelloStep
        id={LAUNCH_ID}
        nonce={NONCE}
        summary={summary}
        presence
        summaryLabel="Loop launch summary"
        approveText="Approve with Windows Hello"
        subject="the loop"
        refusedText="Nothing was started."
        failedText="The loop did not start."
        commit={(id, nonce, signature) => {
          commits.push([id, nonce, signature]);
          return Promise.resolve();
        }}
        onDone={() => undefined}
        onCancel={() => undefined}
        purpose="mc-launch-v1" // (5.2 FX2: required, no default)
      />,
    );
    expect(document.querySelector("[data-summary-headline]")).not.toBeNull();
    expectDisclosure(document.body, collapsed);
    await user.click(screen.getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(commits).toEqual([[LAUNCH_ID, NONCE, "c2lnbmF0dXJl"]]);
    });
    expect(signed).toEqual([{ purpose: "mc-launch-v1", message: `${LAUNCH_ID}\0${NONCE}\0${sha(summary)}` }]);
  });

  it("a settings change with a callout: SettingsHelloDialog signs change_id NUL nonce NUL the shown digest", async () => {
    const committed = route("settings/commit", { ok: true });
    const signed = recordSigner();
    const settings: PreparedSettings = {
      ok: true,
      change_id: "5c6d7e8f-0000-4000-8000-0000000000c1",
      nonce: NONCE,
      summary: SETTINGS_CALLOUT_SUMMARY,
      doc_sha256: "f".repeat(64),
      expires_in_s: 300,
      presence: true,
    };
    const user = userEvent.setup();
    renderApp(
      <SettingsHelloDialog prepared={settings} onClose={() => undefined} onSaved={() => undefined} />,
    );
    const dialog = await screen.findByRole("dialog");
    expect(dialog.querySelector("[data-summary-headline]")).not.toBeNull();
    expectDisclosure(dialog, false); // short: it stays open
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toHaveLength(1);
    });
    expect(signed).toEqual([
      { purpose: "mc-settings-v1", message: `${settings.change_id}\0${NONCE}\0${"f".repeat(64)}` },
    ]);
  });
});
