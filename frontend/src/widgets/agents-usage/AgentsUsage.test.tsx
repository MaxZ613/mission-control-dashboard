import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { AgentsUsage, Cost } from "@/api/agents";
import { total, usageBody } from "@/test/agents";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import { costHint, costText, modelAmount, usageKinds } from "./AgentsUsage";
import def from "./index";

const priced = (usd: number, label: string): Partial<Cost> => ({
  usd,
  complete: true,
  basis: "list_price",
  label,
  priced_requests: 1,
  requests: 1,
});

const body: AgentsUsage = usageBody({
  "claude-code": [
    total(12_000, priced(1.25, "estimate (subscription)")),
    total(480_000, {
      ...priced(31.5, "estimate (subscription)"),
      complete: false,
      priced_requests: 7,
      requests: 9,
    }),
    total(9_000, priced(0.9, "estimate (subscription)")),
  ],
  antigravity: [total(0), total(40_000), total(0)],
});
body.windows.today.models = {
  "claude-code": { "claude-opus-4-6": total(10_000), "claude-haiku-4-5": total(2_000) },
};

const section = (name: string) => screen.getByRole("region", { name: `${name} usage` });

describe("agents-usage: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Agent usage" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.queryByRole("region", { name: "Claude usage" })).not.toBeInTheDocument();
      return;
    }
    const claude = section("Claude");
    expect(within(claude).getByText("12.0K")).toBeInTheDocument();
    expect(within(claude).getByText("480K")).toBeInTheDocument();
    expect(within(claude).getByText("9.0K")).toBeInTheDocument();
    if (privacy === "full") {
      // amounts are masked from full only (plan §5.3); the label stays
      expect(privateLeaks(["$1.25", "$31.50"])).toEqual([]);
    } else {
      expect(within(claude).getByText("$1.25")).toBeInTheDocument();
      expect(within(claude).getByText("≥ $31.50")).toBeInTheDocument();
    }
    expect(within(claude).getAllByText(/estimate \(subscription\)/)).toHaveLength(2);
  });
});

describe("agents-usage: costs", () => {
  it("a fully priced total is $x with its label; a partly priced one is ≥ $x with how many were priced", () => {
    const full = { ...total(1).cost, ...priced(2, "estimate (API list price)") };
    expect(costText(full)).toBe("$2.00");
    expect(costHint(full)).toBe("estimate (API list price)");
    const part = { ...full, complete: false, priced_requests: 2, requests: 5 };
    expect(costText(part)).toBe("≥ $2.00");
    expect(costHint(part)).toBe("estimate (API list price) · 2 of 5 requests priced");
  });

  it("an unknown cost is — with a hint; a masked one says hidden", () => {
    const unknown = total(5).cost;
    expect(costText(unknown)).toBe("—");
    expect(costHint(unknown)).toBe("no price for these models");
    expect(costHint({ ...unknown, requests: 0 })).toBe("no requests");
    expect(costHint({ ...unknown, masked: true })).toBe("hidden");
  });

  it("Antigravity with no price shows — and the hint", () => {
    renderWidget(def, { state: "ok", data: body });
    const ag = section("Antigravity");
    expect(within(ag).getAllByText("—")).toHaveLength(2);
    expect(within(ag).getAllByText("no price for these models")).toHaveLength(2);
  });

  it.each([
    ["estimate (tier-mapped)", "estimated-tier:2026-11-16.1"],
    ["estimate (assumed model)", "estimated-assumed:2026-11-16.1"],
    ["estimate (subscription)", "estimated:2026-11-16.1"],
  ])("shows the server's label for its weakest basis: %s", (label, basis) => {
    const data = usageBody({
      antigravity: [
        total(1, { ...priced(0.42, label), basis }),
        total(1, { ...priced(0.42, label), basis }),
        total(1),
      ],
    });
    renderWidget(def, { state: "ok", data }, "off");
    const ag = section("Antigravity");
    expect(within(ag).getAllByText(label)).toHaveLength(2);
    expect(within(ag).getAllByText("$0.42")).toHaveLength(2);
  });

  it("nothing priced (the server's label is —) shows — and why, never the label", () => {
    const unknown = { label: "—", basis: "unknown", usd: null, requests: 3 };
    const data = usageBody({ antigravity: [total(1, unknown), total(1, unknown), total(1)] });
    renderWidget(def, { state: "ok", data }, "off");
    const ag = section("Antigravity");
    expect(within(ag).getAllByText("—")).toHaveLength(2);
    expect(within(ag).getAllByText("no price for these models")).toHaveLength(2);
  });

  it("a total with billed images adds the server's note (the count) after the label, and after 'hidden' when masked", () => {
    const note = "incl. 2 images";
    const withImages = { ...priced(0.3, "estimate (tier-mapped)"), note };
    expect(costHint({ ...total(1).cost, ...withImages })).toBe(`estimate (tier-mapped) · ${note}`);
    expect(
      costHint({ ...total(1).cost, ...withImages, complete: false, priced_requests: 1, requests: 2 }),
    ).toBe(`estimate (tier-mapped) · 1 of 2 requests priced · ${note}`);
    expect(costHint({ ...total(1).cost, usd: null, masked: true, note })).toBe(`hidden · ${note}`);
    const data = usageBody({ antigravity: [total(1, withImages), total(1, withImages), total(1)] });
    renderWidget(def, { state: "ok", data }, "off");
    expect(within(section("Antigravity")).getAllByText(`estimate (tier-mapped) · ${note}`)).toHaveLength(2);
  });

  it("a cost the server masked shows — and 'hidden' at any level", () => {
    const masked = usageBody({
      "claude-code": [total(1, { usd: null, masked: true }), total(1, { usd: null, masked: true }), total(1)],
    });
    renderWidget(def, { state: "ok", data: masked }, "off");
    expect(within(section("Claude")).getAllByText("hidden")).toHaveLength(2);
  });
});

describe("agents-usage: kinds and models", () => {
  it("lists every kind seen this week, and today's models by tokens", () => {
    expect(usageKinds(body)).toEqual(["claude-code", "antigravity"]);
    renderWidget(def, { state: "ok", data: body });
    const models = within(section("Claude")).getByRole("list", { name: "Claude models today" });
    expect(
      within(models)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["claude-opus-4-610.0K tok", "claude-haiku-4-52.0K tok"]);
  });

  it("names the server's 'other' fold plainly", () => {
    const folded = usageBody({ "claude-code": [total(1), total(1), total(1)] });
    folded.windows.today.models = { "claude-code": { other: total(1) } };
    renderWidget(def, { state: "ok", data: folded });
    expect(screen.getByText("Other models")).toBeInTheDocument();
  });

  it("an image model's row counts its images, not its zero tokens (A8)", () => {
    expect(modelAmount({ ...total(0), images: 2 })).toBe("2 images");
    expect(modelAmount({ ...total(0), images: 1 })).toBe("1 image");
    expect(modelAmount({ ...total(0), images: 0 })).toBe("0 tok");
    expect(modelAmount(total(0))).toBe("0 tok"); // an older server sends no image count
    expect(modelAmount({ ...total(1_500), images: 3 })).toBe("1.5K tok"); // tokens win when there are any
    const withImages = usageBody({ antigravity: [total(1), total(1), total(1)] });
    withImages.windows.today.models = {
      antigravity: { "imagen-3.0-generate-002": { ...total(0), images: 2 } },
    };
    renderWidget(def, { state: "ok", data: withImages });
    expect(screen.getByText("2 images")).toBeInTheDocument();
  });

  it("says when there is no usage this week", () => {
    renderWidget(def, { state: "ok", data: usageBody({}) });
    expect(screen.getByText("No agent usage this week")).toBeInTheDocument();
  });

  it("5.2 RW: a partial answer's header says still loading (one wording with the Agents page), a full one its spans", () => {
    expect(def.meta?.({ ...usageBody({}), partial: true })).toBe("still loading");
    expect(def.meta?.(usageBody({}))).toBe("today · 5 h · 7 days");
  });
});

describe("agents-usage: the enterprise install's reported usage (A3d)", () => {
  const reported = (): AgentsUsage => {
    const data = usageBody({
      "claude-code-3p": [
        total(2_000, priced(0.03, "estimate (API list price)")),
        total(5_000, priced(0.08, "estimate (API list price)")),
        total(1_000),
      ],
    });
    data.windows.today.reported = { "claude-code-3p": total(3_000, priced(0.04, "reported")) };
    data.windows.week.reported = { "claude-code-3p": total(7_000, priced(0.11, "reported")) };
    return data;
  };

  it("shows the reported numbers beside the estimate, under the enterprise name", () => {
    renderWidget(def, { state: "ok", data: reported() }, "off");
    const enterprise = section("Claude (enterprise)");
    expect(within(enterprise).getByText("3.0K today · 7.0K 7 days")).toBeInTheDocument();
    expect(within(enterprise).getByText("usage ledger")).toBeInTheDocument();
    expect(within(enterprise).getByText("$0.11")).toBeInTheDocument(); // the reported 7 days
    expect(within(enterprise).getByText("$0.08")).toBeInTheDocument(); // the estimate, not summed with it
    expect(within(enterprise).queryByText("$0.19")).not.toBeInTheDocument();
  });

  it("without a reported amount only the reported tokens are shown", () => {
    const data = reported();
    data.windows.week.reported = { "claude-code-3p": total(7_000) };
    renderWidget(def, { state: "ok", data }, "off");
    const enterprise = section("Claude (enterprise)");
    expect(within(enterprise).getByText("usage ledger")).toBeInTheDocument();
    expect(within(enterprise).queryByText("Reported 7 days")).not.toBeInTheDocument();
  });

  it("a kind with only reported usage still gets its section; other kinds get no reported line", () => {
    const data = usageBody({ "claude-code": [total(1), total(1), total(1)] });
    data.windows.week.reported = { "claude-code-3p": total(500) };
    expect(usageKinds(data)).toEqual(["claude-code", "claude-code-3p"]);
    renderWidget(def, { state: "ok", data }, "off");
    expect(within(section("Claude (enterprise)")).getByText("0 today · 500 7 days")).toBeInTheDocument();
    expect(within(section("Claude")).queryByText("usage ledger")).not.toBeInTheDocument();
  });

  it("the reported amount is masked at full privacy", () => {
    renderWidget(def, { state: "ok", data: reported() }, "full");
    expect(privateLeaks(["$0.11"])).toEqual([]);
  });
});
