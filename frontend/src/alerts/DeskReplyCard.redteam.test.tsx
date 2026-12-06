import { screen } from "@testing-library/react";
import { http } from "msw";
import { clockTime } from "@/lib/format";
import { beforeEach, describe, expect, it } from "vitest";
import type { AgentsAttention, DeskReply } from "@/api/agents";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, attentionBody, signedJson, yourTurnItem } from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { DeskReplyCard } from "./DeskReplyCard";
import { CARD_TITLE, replyTarget } from "./deskReply";

/*
 * 5.2 D9 RT (red team, goal 3: leak at semi or full privacy; docs/briefs/s5-2-d9-redteam-report.md, way through 2).
 * Fixed in FX3 (the user's decision 2 of 2026-12-02): at semi and full the card names the session by the board's own
 * "#" + 6 hex project tag, at off by its label; the reply's words show at every level.
 *
 * The board names a your-turn session by its project label at privacy off only (core/agents/api.py: "the label at
 * privacy off, null at semi and full"). The desk reply's confirm card gets the label from the collector's `view` answer,
 * which can't know the level (status_route: "whatever the privacy level"), and shows it as is: at semi and full the
 * project's name is on screen in the card while the board beside it hides it. The suite's own tests set privacy "off"
 * only. The reply's words are shown at every level too; whether they should be is the planner's question (the card
 * exists so the user reads them before pasting), so only the label is asserted here.
 */

const RUN = "0a1b2c3d-0000-4000-8000-0000000000d1";
const ID = "d0123456789abcdef";
const LABEL = "CANARYPROJECT";
const TEXT = "yes go ahead";

function reply(): DeskReply {
  return {
    id: ID,
    text: TEXT,
    label: LABEL,
    run_id: RUN,
    until: new Date(Date.now() + 100_000).toISOString(),
    length: TEXT.length,
  };
}

let answer: AgentsAttention;

beforeEach(() => {
  answer = {
    ...attentionBody([], {
      desk: {
        paired: true,
        recent: [],
        open: null,
        reply: { id: ID, until: new Date(Date.now() + 100_000).toISOString() },
      },
    }),
    your_turn: [yourTurnItem({ run_id: RUN, desktop_id: null })],
  };
  server.use(
    http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)),
    http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
      signedJson(request, { ok: true, result: "waiting", reply: reply() }),
    ),
  );
});

describe("RT: the reply card under privacy", () => {
  it.each(["semi", "full"] as const)(
    "never shows the session's project label at privacy %s (as the board hides it)",
    async (privacy) => {
      useSettings.setState({ ...DEFAULT_SETTINGS, privacy });
      renderWithData(<DeskReplyCard clipboard={() => undefined} />);
      const card = await screen.findByRole("dialog", { name: CARD_TITLE });
      expect(card).toHaveTextContent(TEXT); // the card is up, with the words (precondition)
      expect(card).not.toHaveTextContent(LABEL);
      // FX3: the board's own tag still says which session (yourTurnItem's project_hash h:c3d4e5f6a7b80003)
      expect(card.querySelector("[data-reply-target]")).toHaveTextContent(/^#c3d4e5$/);
    },
  );

  it.each(["semi", "full"] as const)(
    "as the collector really serves it at privacy %s (no project, no hash on the row): named by when its turn ended",
    async (privacy) => {
      // core/agents/api.py _names: project and project_hash are null at semi and full
      const endedAt = "2026-11-16T11:55:00.000Z";
      answer = {
        ...answer,
        your_turn: [
          yourTurnItem({
            run_id: RUN,
            desktop_id: null,
            project: null,
            project_masked: true,
            project_hash: null,
            ended_at: endedAt,
          }),
        ],
      };
      useSettings.setState({ ...DEFAULT_SETTINGS, privacy });
      renderWithData(<DeskReplyCard clipboard={() => undefined} />);
      const card = await screen.findByRole("dialog", { name: CARD_TITLE });
      expect(card).toHaveTextContent(TEXT);
      expect(card).not.toHaveTextContent(LABEL);
      expect(card.querySelector("[data-reply-target]")).toHaveTextContent(
        `the session whose turn ended at ${clockTime(Date.parse(endedAt) / 1000)}`,
      );
    },
  );

  it("shows the label, and the words, at privacy off", async () => {
    useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
    renderWithData(<DeskReplyCard clipboard={() => undefined} />);
    const card = await screen.findByRole("dialog", { name: CARD_TITLE });
    expect(card).toHaveTextContent(TEXT);
    expect(card.querySelector("[data-reply-target]")).toHaveTextContent(new RegExp(`^${LABEL}$`));
    expect(card).not.toHaveTextContent("#c3d4e5");
  });

  it.each(["semi", "full"] as const)(
    "says a session, never the label, at privacy %s when the board has no row for the reply's run",
    async (privacy) => {
      answer = { ...answer, your_turn: [yourTurnItem({ run_id: "another-run", desktop_id: null })] };
      useSettings.setState({ ...DEFAULT_SETTINGS, privacy });
      renderWithData(<DeskReplyCard clipboard={() => undefined} />);
      const card = await screen.findByRole("dialog", { name: CARD_TITLE });
      expect(card).toHaveTextContent(TEXT);
      expect(card).not.toHaveTextContent(LABEL);
      expect(card.querySelector("[data-reply-target]")).toHaveTextContent(/^a session$/);
    },
  );
});

describe("RT: two sessions whose turns ended in the same minute", () => {
  it("get the seconds too at semi, so the card still says which one; a lone row keeps the minute", () => {
    const row = (run_id: string, ended_at: string) => ({ run_id, project_hash: null, ended_at });
    const mine = "2026-11-16T11:55:07.000Z";
    const minute = clockTime(Date.parse(mine) / 1000);
    const target = { label: LABEL, run_id: RUN };
    expect(replyTarget(target, [row(RUN, mine), row("other", "2026-11-16T11:55:41.000Z")], "semi")).toBe(
      `the session whose turn ended at ${minute}:07`,
    );
    expect(replyTarget(target, [row(RUN, mine), row("other", "2026-11-16T11:58:00.000Z")], "semi")).toBe(
      `the session whose turn ended at ${minute}`,
    );
  });
});
