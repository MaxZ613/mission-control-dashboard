import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { ports } from "../scripts/lib.mjs";
import { shotsDir } from "./helpers/shots";

// 5.2 WU (docs/briefs/s5-2-wu-warmup-flicker.md): Running now holds steady while the backend warms up. The demo replays a
// restarted backend's warm-up (tools/demo_agents.py WarmupFeed: loading, then four half-read boards: an old run shown
// working, a second beside it, an empty board, real rows in another order with a pill changed; then the full board).
// Every drawn state of the Running now card is recorded in the page (a MutationObserver: each DOM change, so every frame
// that differs), and the row set may only grow until the full answer arrives: the churn (a row that leaves and comes back,
// or any row drawn before the full board that it does not hold) is 0.
// The page polls the live answer every 15 s (its change notices are throttled to one per 10 s): the page's clock is
// installed and moved past a poll for each step, so a step is seen at once.

const SHOTS = shotsDir("s5-2-wu");
const { vitePort } = ports();
const HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const POLL_MS = 15_500;

async function feed(page: Page, route: "" | "/next" | "/stop") {
  const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/warmup${route}`, { headers: HEADERS });
  expect(answer.ok()).toBe(true);
  return (await answer.json()) as { step: number | null };
}

interface Frame {
  rows: string[];
  mark: boolean;
  loading: boolean;
}

/** Starts recording every drawn state of the Running now card into `window.__wuFrames`. */
async function record(page: Page) {
  await page.evaluate(() => {
    const card = document.querySelector('[data-page-card="running"]');
    if (card === null) throw new Error("no Running now card");
    const frames: { rows: string[]; mark: boolean; loading: boolean }[] = [];
    const snap = () => {
      const rows = [...card.querySelectorAll("[data-run-item]")].map(
        (el) => el.getAttribute("data-run-item") ?? "",
      );
      const text = card.textContent;
      const frame = { rows, mark: text.includes("still loading"), loading: text.includes("Loading agents") };
      const last = frames[frames.length - 1];
      if (last === undefined || JSON.stringify(last) !== JSON.stringify(frame)) frames.push(frame);
    };
    snap();
    new MutationObserver(snap).observe(card, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
    });
    (window as unknown as { __wuFrames: typeof frames }).__wuFrames = frames;
  });
}
const frames = (page: Page) =>
  page.evaluate(() => (window as unknown as { __wuFrames: Frame[] }).__wuFrames.slice());

/** Moves the page's clock past a live poll and waits for that answer (and its drawing). */
async function poll(page: Page) {
  // a live request made after the feed moved (one already in flight may still carry the step before), and its answer
  const progress = { done: false };
  const answered = page
    .waitForRequest((r) => r.url().includes("/api/agents/live"), { timeout: 30_000 })
    .then((r) => r.response())
    .then(() => {
      progress.done = true;
    });
  // one second of page time at a time, with real time between: a request in flight gets its answer long before its own
  // 10 s timeout could fire (a single 15 s jump would abort it and mark the board stale)
  for (let t = 0; t < 4 * POLL_MS && !progress.done; t += 1_000) {
    await page.clock.runFor(1_000);
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  await answered;
  await page.clock.runFor(200);
  await new Promise((resolve) => setTimeout(resolve, 200)); // the page draws it
}

/** Rows that left the drawn board and came back, and rows drawn before the full board that it does not hold. */
function churn(seen: Frame[], full: string[]) {
  const gone = new Set<string>();
  let back = 0;
  let prev: string[] = [];
  for (const { rows } of seen) {
    for (const r of rows) if (gone.has(r)) back += 1;
    for (const r of prev) if (!rows.includes(r)) gone.add(r);
    for (const r of rows) gone.delete(r);
    prev = rows;
  }
  const strangers = new Set(seen.flatMap((f) => f.rows).filter((r) => !full.includes(r))).size;
  return { back, strangers };
}

const board = (page: Page) => page.getByRole("region", { name: "Running now" });

async function openAgents(page: Page, theme: "dark" | "light", width: number) {
  await page.clock.install();
  await openApp(page, { theme, viewport: { width, height: width < 768 ? 800 : 900 } });
  if (width <= 720) {
    // (the narrow layout: the sidebar is a menu)
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: "Agents" }).click();
  } else
    await page
      .getByRole("navigation", { name: "Main" })
      .getByRole("button", { name: /^Agents/ })
      .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
}

const shot = (page: Page, name: string) =>
  board(page).screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

test.afterEach(async ({ page }) => {
  await feed(page, "/stop");
});

for (const width of [1280, 360]) {
  for (const theme of ["dark", "light"] as const) {
    test(`${String(width)} px ${theme}: a warm page holds its board through the warm-up, marked; then the full board`, async ({
      page,
    }) => {
      await openAgents(page, theme, width);
      await expect(board(page).getByRole("tree", { name: "Live agents" })).toBeVisible();
      await record(page);
      const before = (await frames(page))[0]?.rows ?? [];
      expect(before.length).toBeGreaterThan(1);
      expect((await feed(page, "")).step).toBe(0);
      await poll(page);
      for (let step = 1; step < 5; step += 1) {
        expect((await feed(page, "/next")).step).toBe(step);
        await poll(page);
        await expect(board(page).getByText(/live · still loading/)).toBeVisible();
        if (step === 3) await shot(page, `partial-${String(width)}-${theme}`); // (the server's board is empty here)
      }
      const during = await frames(page);
      for (const f of during) expect(f.rows).toEqual(before); // the last full board, as it was, through every step
      expect((await feed(page, "/next")).step).toBeNull(); // the full answer again
      await poll(page);
      // (one more poll at most: an answer already in flight may carry the last step, and the demo's own keep-alive can
      // make one ready answer partial, which is drawn as served with the same mark)
      for (
        let i = 0;
        i < 2 &&
        (await board(page)
          .getByText(/live · still loading/)
          .count()) > 0;
        i += 1
      )
        await poll(page);
      await expect(board(page).getByText(/live · still loading/)).toHaveCount(0);
      await shot(page, `full-${String(width)}-${theme}`);
      const seen = await frames(page);
      const full = seen[seen.length - 1]?.rows ?? [];
      expect(full).toEqual(before);
      expect(churn(seen, full)).toEqual({ back: 0, strangers: 0 });
      expect(seen.some((f) => f.rows.length === 0)).toBe(false);
    });
  }

  test(`${String(width)} px: a first load during the warm-up shows Loading, never a half-read row; then the board`, async ({
    page,
  }) => {
    await feed(page, "");
    await feed(page, "/next"); // the first half-read board is being served when the page opens
    await openAgents(page, "dark", width);
    await expect(board(page).getByText("Loading agents…")).toBeVisible();
    await record(page);
    for (let step = 2; step < 5; step += 1) {
      expect((await feed(page, "/next")).step).toBe(step);
      await poll(page);
      await expect(board(page).getByText("Loading agents…")).toBeVisible();
    }
    expect((await feed(page, "/next")).step).toBeNull();
    await poll(page);
    await expect(board(page).getByRole("tree", { name: "Live agents" })).toBeVisible();
    const seen = await frames(page);
    const full = seen[seen.length - 1]?.rows ?? [];
    expect(full.length).toBeGreaterThan(1);
    // the row set only grows: nothing, then the full board (and nothing else) from its first drawing on
    const first = seen.findIndex((f) => f.rows.length > 0);
    expect(first).toBeGreaterThan(0);
    for (const f of seen.slice(first)) expect(f.rows).toEqual(full);
    expect(churn(seen, full)).toEqual({ back: 0, strangers: 0 });
  });
}
