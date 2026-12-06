import { createHash, createHmac } from "node:crypto";
import path from "node:path";
import { expect, test, type Page, type Route } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { findLeaks, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";
import { expandAll } from "./helpers/tree";

// Stage 3 A3d against the demo server: the enterprise Claude install (Claude-3p). The demo store has no enterprise run,
// so this spec adds one to the demo's own answers (live, usage, health) and signs them again with the demo key the way
// the demo server does: the board labels it "Claude (enterprise)" with a ringed badge and no jump link, the usage
// widget shows its API-list estimate with the usage ledger's reported numbers beside it, and Settings → Agents data
// lists the install as a source with its status.

const SHOTS = shotsDir("s3-a3d");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });

/** The demo signer's public key (frontend/src/api/agentsSigner.ts DEMO_KEY_HEX; never a real secret). */
const DEMO_KEY = Buffer.from(
  "2ee9135b562ba25607ed6c1a" + "ac4af2a38cbf49c42648" + "d2e1ac705d69995d4fae",
  "hex",
);
const KIND = "claude-code-3p";
const RUN_ID = "3d3d3d3d-3d3d-5d3d-8d3d-3d3d3d3d3d3d";

type Json = Record<string, unknown>;

/** Answers the route with the demo's own answer changed by `edit`, signed with the demo key. */
function resigned(edit: (body: Json) => Json) {
  return async (route: Route) => {
    const upstream = await route.fetch();
    const text = JSON.stringify(edit((await upstream.json()) as Json));
    const nonce = (route.request().headers()["x-mc-auth"] ?? "").split(".")[2] ?? "";
    const digest = createHash("sha256").update(text).digest("hex");
    const proof = createHmac("sha256", DEMO_KEY)
      .update(["mc-api-resp-v1", nonce, "200", digest].join("\0"))
      .digest("hex");
    await route.fulfill({
      status: 200,
      headers: { ...upstream.headers(), "content-type": "application/json", "x-mc-auth-response": proof },
      body: text,
    });
  };
}

const cost = (usd: number | null, label: string) => ({
  usd,
  complete: usd !== null,
  basis: usd === null ? "unknown" : label === "reported" ? "reported" : "list_price",
  label,
  note: null,
  priced_requests: usd === null ? 0 : 4,
  requests: 4,
  masked: false,
});
const total = (tokens: number, usd: number | null, label: string) => ({
  input: Math.round(tokens * 0.2),
  output: Math.round(tokens * 0.05),
  cache_read: Math.round(tokens * 0.7),
  cache_write: tokens - Math.round(tokens * 0.2) - Math.round(tokens * 0.05) - Math.round(tokens * 0.7),
  total: tokens,
  requests: 4,
  cost: cost(usd, label),
});

function withEnterpriseRun(body: Json): Json {
  const groups = body["groups"] as { root_run_id: string; runs: Json[] }[];
  const template = groups[0]?.runs[0] ?? {};
  const run = {
    ...template,
    run_id: RUN_ID,
    kind: KIND,
    model: "claude-opus-5-5",
    status: "working",
    pill: "working",
    waiting_for: null,
    desktop_id: null, // no jump link: claude:// opens the main app, not this install
    children: [],
    tokens_today: 18_400,
    title: null,
  };
  const counts = body["counts"] as Json;
  return {
    ...body,
    counts: { ...counts, working: (counts["working"] as number) + 1 },
    groups: [{ root_run_id: RUN_ID, runs: [run] }, ...groups],
  };
}

function withEnterpriseUsage(body: Json): Json {
  const windows = body["windows"] as Record<string, Json>;
  const add = (name: string, tokens: number, usd: number, reported: number, reportedUsd: number | null) => {
    const w = windows[name] as Json;
    return {
      ...w,
      kinds: { ...(w["kinds"] as Json), [KIND]: total(tokens, usd, "estimate (API list price)") },
      models: {
        ...(w["models"] as Json),
        [KIND]: { "claude-opus-5-5": total(tokens, usd, "estimate (API list price)") },
      },
      reported: {
        ...((w["reported"] as Json | undefined) ?? {}),
        [KIND]: total(reported, reportedUsd, "reported"),
      },
    };
  };
  return {
    ...body,
    windows: {
      today: add("today", 18_400, 0.42, 19_100, null),
      week: add("week", 96_000, 2.1, 98_500, 2.24),
      five_hours: add("five_hours", 18_400, 0.42, 19_100, null),
    },
  };
}

function withInstance(state: string, sessions: number, skipped: number) {
  return (body: Json): Json => ({
    ...body,
    collector_detail: {
      ...(body["collector_detail"] as Json),
      instances: { [KIND]: { state, sessions, skipped } },
    },
  });
}

const path_ = (name: string) => (url: URL) => url.pathname === `/api/agents/${name}`;

async function openAgents(page: Page, theme: "dark" | "light" = "dark") {
  await page.route(path_("live"), resigned(withEnterpriseRun));
  await page.route(path_("usage"), resigned(withEnterpriseUsage));
  await openApp(page, { theme });
  await openAgentsGrid(page);
  await expandAll(page.getByRole("tree", { name: "Live agents" })); // B6b: the grid's families start closed
}

test("the board labels the enterprise run Claude (enterprise), ringed, with no jump link", async ({
  page,
}) => {
  await openAgents(page);
  const badge = page
    .getByRole("tree", { name: "Live agents" })
    .getByRole("img", { name: "Claude (enterprise)" });
  await expect(badge).toBeVisible();
  await expect(badge).toHaveAttribute("title", "Claude (enterprise)");
  const ring = await badge.evaluate((el) => getComputedStyle(el).boxShadow);
  expect(ring).not.toBe("none");
  await expect(
    page.getByRole("tree", { name: "Live agents" }).getByText("claude-opus-5-5 · enterprise"),
  ).toBeVisible();
  const plain = page
    .getByRole("tree", { name: "Live agents" })
    .getByRole("img", { name: "Claude", exact: true });
  expect(await plain.first().evaluate((el) => getComputedStyle(el).boxShadow)).toBe("none");
  const row = page.getByRole("treeitem").filter({ has: badge }).last();
  await expect(row.getByRole("link")).toHaveCount(0);
  await expect(row.getByRole("button", { name: /open|jump/i })).toHaveCount(0);
  await page
    .getByRole("region", { name: "Agents" })
    .first()
    .screenshot({
      path: path.join(SHOTS, "board-enterprise-dark.png"),
      animations: "disabled",
    });
});

test("the usage widget shows the enterprise estimate under API billing and the reported numbers beside it", async ({
  page,
}) => {
  await openAgents(page);
  const usage = page.getByRole("region", { name: "Claude (enterprise) usage" });
  await expect(usage).toBeVisible();
  await expect(usage.getByText("estimate (API list price)").first()).toBeVisible();
  await expect(usage.getByText("19.1K today · 98.5K 7 days")).toBeVisible();
  await expect(usage.getByText("usage ledger")).toBeVisible();
  await expect(usage.getByText("$2.24")).toBeVisible(); // reported, 7 days
  await expect(usage.getByText("$2.10")).toBeVisible(); // the estimate, 7 days: never summed with it
  await usage.scrollIntoViewIfNeeded();
  await page.getByRole("region", { name: "Agent usage" }).screenshot({
    path: path.join(SHOTS, "usage-enterprise-dark.png"),
    animations: "disabled",
  });
  await setPrivacy(page, "full");
  await expect(usage.getByText("19.1K today · 98.5K 7 days")).toBeVisible(); // token counts are not private
  expect(await findLeaks(page, ["$2.24", "$2.10"])).toEqual([]);
});

test("Settings → Agents data lists the install with its status", async ({ page }) => {
  await page.route(path_("health"), resigned(withInstance("watching", 3, 0)));
  for (const theme of ["dark", "light"] as const) {
    await openApp(page, { theme, viewport: { width: 1440, height: 1400 } });
    await openSettingsTab(page, "Agents");
    await expect(card(page).getByText("Claude (enterprise)")).toBeVisible();
    await expect(card(page).getByText("Watching 3 sessions")).toBeVisible();
    await card(page).getByText("Claude (enterprise)").scrollIntoViewIfNeeded();
    await card(page).screenshot({
      path: path.join(SHOTS, `settings-source-${theme}.png`),
      animations: "disabled",
    });
  }
  await page.unroute(path_("health"));
  await page.route(path_("health"), resigned(withInstance("absent", 0, 0)));
  await page.reload();
  await openSettingsTab(page, "Agents");
  await expect(card(page).getByText("Not found")).toBeVisible();
  await shot(page, "settings-not-found-light");
});
