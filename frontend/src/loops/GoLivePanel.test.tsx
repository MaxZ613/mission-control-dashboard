import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "@/api/agentsSigner";
import {
  PresenceError,
  presenceMessage,
  setPresenceSigner,
  type PresencePurpose,
  type PresenceSigner,
} from "@/security/presenceSigner";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { loopDetailSchema, preparedCardSchema, type LoopDetail, type Promotion } from "./api";
import { GOLIVE_WORDS } from "./GoLivePanel";
import { LoopBody } from "./LoopPage";
import {
  FIXTURES,
  fixture,
  loopsHandlers,
  must,
  preparedCardBody,
  preparedPromotionBody,
  promotionBody,
  REPO_CAL,
  VERSION_B,
  VERSION_C,
} from "./testing";

/* 5.2 D3: the loop page's going-live panel: go-live, shadow and revert each under its own Hello purpose. */

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

function recorder() {
  const signed: [PresencePurpose, Uint8Array][] = [];
  setPresenceSigner(
    signerWith((purpose, message) => {
      signed.push([purpose, message]);
      return Promise.resolve("c2ln");
    }),
  );
  return signed;
}

afterEach(() => {
  setPresenceSigner(null);
});

function renderWith(promotion: Promotion | null, key: "approved" | "pending" = "approved") {
  const { detail, now } = FIXTURES[key];
  const d: LoopDetail = { ...detail, promotion };
  return renderWithData(<LoopBody detail={d} privacy="semi" now={now} />);
}

function panel(): HTMLElement {
  return must(document.querySelector<HTMLElement>("[data-golive]"), "the going-live panel");
}

describe("the going-live panel", () => {
  it("is absent when the collector serves no promotion (a 5.1 collector)", () => {
    renderWith(null);
    expect(document.querySelector("[data-golive]")).toBeNull();
  });

  it("an old collector's detail without `promotion` still parses, as null", () => {
    const raw = { ...fixture("approved") } as Record<string, unknown>;
    delete raw["promotion"];
    expect(loopDetailSchema.parse(raw).promotion).toBeNull();
  });

  it("a malformed promotion is dropped, never half-shown", () => {
    const raw = { ...fixture("approved"), promotion: { ...promotionBody(), repo: "../etc" } };
    expect(loopDetailSchema.parse(raw).promotion).toBeNull();
  });

  it("says what is live, asks the collector's question, and offers shadow first when it recommends it", () => {
    renderWith(promotionBody());
    const p = panel();
    // 5.2 UV: inside its trust fold the panel is named by the fold's name (no second heading)
    expect(p).toHaveAccessibleName(GOLIVE_WORDS.heading);
    expect(within(p).queryByRole("heading")).toBeNull();
    expect(p).toHaveTextContent("Live now: version 5");
    expect(p).toHaveTextContent("Shadow test it first?");
    const group = within(p).getByRole("group", { name: "Going live: version 7" });
    const buttons = within(group).getAllByRole("button");
    expect(buttons.map((b) => b.textContent)).toEqual(["Shadow test first", "Make it live"]);
    expect(within(p).getByRole("button", { name: "Put back version 3" })).toBeEnabled();
  });

  it("a version with no shadow possible offers only Make it live", () => {
    const c = must(promotionBody().candidates[0]);
    renderWith(
      promotionBody({
        candidates: [
          {
            ...c,
            shadow_possible: false,
            no_shadow: "no_fresh_items",
            recommend: "go_live",
            question: "No fresh items: shadow isn't possible; approve to make it live.",
          },
        ],
      }),
    );
    const group = within(panel()).getByRole("group", { name: "Going live: version 7" });
    expect(
      within(group)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Make it live"]);
  });

  it("nothing is offered while the loop runs", () => {
    renderWith(promotionBody({ blocked: "run_live" }));
    const p = panel();
    expect(p).toHaveTextContent(GOLIVE_WORDS.runLive);
    for (const b of within(p).getAllByRole("button")) expect(b).toBeDisabled();
  });

  it("an unreadable history says so and offers nothing", () => {
    renderWith(
      promotionBody({
        readable: false,
        active: null,
        blocked: "history_unreadable",
        candidates: [],
        reverts: [],
      }),
    );
    expect(panel()).toHaveTextContent(GOLIVE_WORDS.unreadable);
    expect(within(panel()).queryAllByRole("button")).toEqual([]);
  });

  it("Make it live signs under mc-golive-v1 over the prepared summary, then commits", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    const signed = recorder();
    renderWith(promotionBody());
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: "Make it live" }));
    const dialog = await screen.findByRole("dialog", { name: "Make version 7 live?" });
    // the fixed lines are in the summary, never the headline
    const lead = must(dialog.querySelector("[data-summary-lead]"));
    expect(lead).toHaveTextContent("Change: make version 7 the live version");
    expect(lead.textContent).not.toContain("Target:");
    await user.click(within(dialog).getByRole("button", { name: "Make it live with Windows Hello" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(panel()).toHaveTextContent("Version 7 is live.");
    const prepared = preparedPromotionBody();
    expect(posts).toEqual([
      ["promote/prepare", { repo: REPO_CAL, action: "go_live", target: VERSION_B, privacy: "semi" }],
      ["promote/commit", { prepare_id: prepared.prepare_id, nonce: prepared.nonce, signature: "c2ln" }],
    ]);
    expect(signed).toHaveLength(1);
    expect(must(signed[0])[0]).toBe("mc-golive-v1");
    expect(must(signed[0])[1]).toEqual(
      presenceMessage(prepared.prepare_id, prepared.nonce, await sha256Hex(prepared.summary)),
    );
  });

  it.each([
    ["shadow", "Shadow test first", "mc-shadow-v1", "Shadow test version 7?", "Start with Windows Hello"],
    ["revert", "Put back version 3", "mc-revert-v1", "Put back version 3?", "Put back with Windows Hello"],
  ] as const)("%s signs under its own purpose", async (action, button, purpose, title, hello) => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        onPost: (route, body) => posts.push([route, body]),
        preparedPromotion: preparedPromotionBody({ action, purpose }),
      }),
    );
    const signed = recorder();
    renderWith(promotionBody());
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: button }));
    const dialog = await screen.findByRole("dialog", { name: title });
    await user.click(within(dialog).getByRole("button", { name: hello }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(signed.map((s) => s[0])).toEqual([purpose]);
    expect(posts[0]).toEqual([
      "promote/prepare",
      { repo: REPO_CAL, action, target: action === "revert" ? VERSION_C : VERSION_B, privacy: "semi" },
    ]);
  });

  it("a prepare answer naming a purpose outside go-live, revert and shadow is refused before Hello", async () => {
    server.use(
      ...loopsHandlers({
        preparedPromotion: { ...preparedPromotionBody(), purpose: "mc-launch-v1" } as never,
      }),
    );
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined); // the schema refusal is reported
    const signed = recorder();
    renderWith(promotionBody());
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: "Make it live" }));
    expect(await within(panel()).findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(signed).toEqual([]);
    expect(warn).toHaveBeenCalled();
  });

  it("a Hello no commits nothing and says so", async () => {
    const posts: string[] = [];
    server.use(...loopsHandlers({ onPost: (route) => posts.push(route) }));
    setPresenceSigner(signerWith(() => Promise.reject(new PresenceError("cancelled"))));
    renderWith(promotionBody());
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: "Make it live" }));
    const dialog = await screen.findByRole("dialog", { name: "Make version 7 live?" });
    await user.click(within(dialog).getByRole("button", { name: "Make it live with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Windows Hello did not approve making version 7 live. Nothing was changed.",
    );
    expect(posts).toEqual(["promote/prepare"]);
  });

  it("a refused prepare is one line and opens no dialog", async () => {
    server.use(
      ...loopsHandlers({
        fail: {
          "promote/prepare": {
            status: 409,
            message: "Stop the loop first: nothing goes live while it runs. Nothing was changed.",
            error: "run live",
          },
        },
      }),
    );
    recorder();
    renderWith(promotionBody());
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: "Make it live" }));
    expect(await within(panel()).findByRole("alert")).toHaveTextContent("Stop the loop first");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a running shadow shows its progress and spend; ending it early needs no Hello", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    const signed = recorder();
    renderWith(
      promotionBody({
        blocked: "shadow_running",
        shadow: {
          target: VERSION_B,
          number: 7,
          batch: 1,
          items: 12,
          needed: 10,
          margin: 0.03,
          cost_cap_usd: 2,
          spent_usd: 0.05,
          step: "active",
        },
      }),
    );
    const p = panel();
    expect(within(p).getByRole("status")).toHaveTextContent(
      "Shadow test of version 7: 12 new items, now on the live version. Spent $0.05 of its $2.00 cap.",
    );
    expect(within(p).getByRole("button", { name: "Make it live" })).toBeDisabled();
    const user = userEvent.setup();
    await user.click(within(p).getByRole("button", { name: GOLIVE_WORDS.endEarly }));
    await waitFor(() => {
      expect(p).toHaveTextContent("The shadow test was ended early. Nothing went live.");
    });
    expect(posts).toEqual([["shadow/stop", { repo: REPO_CAL }]]);
    expect(signed).toEqual([]);
  });

  it("a shadow only the record still holds says so and can be ended", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    renderWith(promotionBody({ blocked: "shadow_running", shadow: null }));
    const p = panel();
    expect(within(p).getByRole("status")).toHaveTextContent(GOLIVE_WORDS.leftover);
    const user = userEvent.setup();
    await user.click(within(p).getByRole("button", { name: GOLIVE_WORDS.endEarly }));
    await waitFor(() => {
      expect(posts).toEqual([["shadow/stop", { repo: REPO_CAL }]]);
    });
  });
});

describe("a card's decision (5.2 D3: its own purpose)", () => {
  it("signs under mc-card-v1 when the collector names it", async () => {
    server.use(...loopsHandlers({ preparedCard: preparedCardBody({ purpose: "mc-card-v1" }) }));
    const signed = recorder();
    renderWith(null, "pending");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve version 3?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(signed.map((s) => s[0])).toEqual(["mc-card-v1"]);
  });

  it.each([
    ["names no purpose (the old 5.1 fallback)", undefined],
    ["names the launch purpose", "mc-launch-v1"],
  ] as const)(
    "a card answer that %s is refused before Hello, never signed as a launch (5.2 FX2, D9 S-L1)",
    async (_case, purpose) => {
      const rest: Record<string, unknown> = { ...preparedCardBody() };
      delete rest["purpose"];
      const answer = purpose === undefined ? rest : { ...rest, purpose };
      server.use(...loopsHandlers({ preparedCard: answer as never }));
      const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined); // the schema refusal is reported
      const signed = recorder();
      renderWith(null, "pending");
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: "Approve" }));
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(signed).toEqual([]);
      expect(warn).toHaveBeenCalled();
    },
  );

  it("a card answer naming any other purpose is refused (never signed as a go-live)", () => {
    expect(preparedCardSchema.safeParse({ ...preparedCardBody(), purpose: "mc-golive-v1" }).success).toBe(
      false,
    );
  });
});

describe("a superseding card's Details (5.2 FX2, after FX3's one-line glance)", () => {
  function renderCard(over: Partial<NonNullable<LoopDetail["card"]>>) {
    const { detail, now } = FIXTURES.pending;
    const card = { ...must(detail.card), ...over };
    const view = renderWithData(<LoopBody detail={{ ...detail, card }} privacy="semi" now={now} />);
    const details = must(
      document.querySelector<HTMLElement>('[data-fold="card-details"]'),
      "the card's Details",
    );
    return { details, view };
  }

  function rowOf(details: HTMLElement, term: string): string | null {
    const dt = [...details.querySelectorAll("dt")].find((d) => d.textContent === term);
    return dt?.nextElementSibling?.textContent ?? null;
  }

  it("names the version it builds on when that is not the one it was judged against", () => {
    const { details } = renderCard({ version: 5, against: 3, parent: 4, replaces: "x:card1" });
    expect(rowOf(details, "Builds on")).toBe("Version 4");
    expect(rowOf(details, "Compared with")).toMatch(/^Version 3 /);
  });

  it("has no such row on a plain card or when it builds on the version it was judged against", () => {
    const plain = renderCard({ version: 5, against: 3, parent: 4, replaces: null });
    expect(rowOf(plain.details, "Builds on")).toBeNull();
    plain.view.unmount();
    const same = renderCard({ version: 5, against: 3, parent: 3, replaces: "x:card1" });
    expect(rowOf(same.details, "Builds on")).toBeNull();
  });
});
