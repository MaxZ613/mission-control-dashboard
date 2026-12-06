import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { enrolDemoHello, pairDeskWithHello, resetDemoHello } from "./helpers/hello";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 RP against the demo server: the desk's reply. POST /api/demo/agents/desk-reply (demo server only, the text in
// the JSON body) stands in for the desk tool's signed call; the demo runs the collector's own rules
// (core/agents/desk_reply.py). The app learns of the reply from the attention answer's marker, shows the confirm card
// with the full text and the target, and "Copy and open" copies it and opens the session (the browser stand-in records
// the session it was asked to open). Nothing is ever typed into a session: the user pastes and presses Enter there.

const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const POLL = { timeout: 30_000 }; // the attention answer is polled every 15 s
const TEXT = "Synthetic reply: yes, go ahead with option 2";

async function demo(page: Page, route: string, data?: unknown) {
  const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/${route}`, {
    headers: DEMO_HEADERS,
    ...(data === undefined ? {} : { data }),
  });
  expect(answer.ok()).toBe(true);
  return (await answer.json()) as {
    status?: number;
    result?: string;
    reason?: string;
    id?: string;
    ref?: number;
  };
}

/** Pairs the desk in Settings → Notifications → Desk (the app's real signed settings route), then raises one finished
 * turn: the one main session in "your turn" a reply can go to. */
async function pairAndRaise(page: Page) {
  await enrolDemoHello(page); // 5.2 AS: pairing goes through its Windows Hello step
  await pairDeskWithHello(page);
  await demo(page, "raise-b4?kind=finished");
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
  await resetDemoHello(request);
});

for (const width of [1280, 360] as const) {
  test(`a desk reply waits for the user, then Copy and open copies it and opens the session (${String(width)} px)`, async ({
    page,
    context,
  }) => {
    test.slow(); // it waits for the attention poll
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: APP_ORIGIN });
    await openApp(page, { viewport: { width, height: 900 } });
    await pairAndRaise(page);

    const made = await demo(page, "desk-reply", { text: TEXT });
    expect(made).toMatchObject({ status: 200, result: "done", reason: "waiting" });

    const card = page.getByRole("dialog", { name: "Reply from the desk" });
    await expect(card).toBeVisible(POLL);
    await expect(card.getByLabel("The reply")).toHaveText(TEXT);
    await expect(card.getByText(/Nothing is sent until you paste it there and press Enter/)).toBeVisible();
    const inView = await card.evaluate((el) => {
      const r = el.getBoundingClientRect();
      return r.left >= 0 && r.right <= window.innerWidth && r.bottom <= window.innerHeight;
    });
    expect(inView).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)).toBe(
      false,
    );
    const axe = await new AxeBuilder({ page }).include('[role="dialog"]').analyze();
    expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);

    await card.getByRole("button", { name: "Copy and open" }).click();
    await expect(card.getByText(/^Copied\./)).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(TEXT);
    const opened = await page.evaluate(() => globalThis.__mcSessions?.opened ?? []);
    expect(opened.length).toBe(1);
    expect(opened[0]).toMatch(/^local_[0-9a-f-]{36}$/);

    await card.getByRole("button", { name: "Close" }).click();
    await expect(card).toBeHidden();

    // the desk's log in Settings: the reply by its length, never its words
    await openSettingsTab(page, "Notifications");
    const log = page.getByRole("list", { name: "Recent desk commands, newest first" });
    await expect(log.getByText(`Reply (${String(TEXT.length)} characters)`).first()).toBeVisible(POLL);
    await expect(log.getByText("copied and opened")).toBeVisible(POLL);
    await expect(page.getByText(TEXT)).toHaveCount(0);
  });
}

// The screen check (CLAUDE.md §3): the card against an untidy case, at 1280 and 360 px in both themes. Two sessions
// wait (so the desk must name one: plain "oldest" is refused), the reply is the longest the desk sends (120
// characters), and the session moves on before the tap (the desk marks it seen), so the card ends on "changed".
const LONG =
  "Yes, go ahead with option 2, but keep the old endpoint for a week, add a test for the empty case first, then push it now";
const SHOTS = shotsDir("s5-2-rp");

for (const theme of ["dark", "light"] as const) {
  for (const width of [1280, 360] as const) {
    test(`screen check: two waiting, a 120-character reply, then the session changes (${theme}, ${String(width)} px)`, async ({
      page,
    }) => {
      test.slow();
      await openApp(page, { theme, viewport: { width, height: 900 } });
      await enrolDemoHello(page); // 5.2 AS: pairing goes through its Windows Hello step
      await pairDeskWithHello(page);
      await demo(page, "raise-b4?kind=finished");
      await demo(page, "raise-b4?kind=finished");
      expect(await demo(page, "desk-reply", { text: LONG })).toMatchObject({ reason: "ambiguous" });
      await page.waitForTimeout(10_500); // the 10 s gap between reply requests (the refused one counted)
      // the desk names one by its ref (the demo's "first-main" picks the first main session's ref for it)
      const named = await demo(page, "desk-reply", { text: LONG, target: "first-main" });
      expect(named).toMatchObject({ reason: "waiting" });
      const ref = named.ref ?? -1;
      await page.keyboard.press("Escape");
      const card = page.getByRole("dialog", { name: "Reply from the desk" });
      await expect(card).toBeVisible(POLL);
      expect(LONG.length).toBe(120); // the longest reply the desk sends
      await expect(card.getByLabel("The reply")).toHaveText(LONG);
      await expect(card.getByText("Only use this if you just said it to the desk.")).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)).toBe(
        false,
      );
      await page.screenshot({
        path: path.join(SHOTS, `waiting-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
      const seen = await page.request.post(
        `${DEMO_URL}/api/demo/agents/desk-command?command=seen&target=${String(ref)}`,
        { headers: DEMO_HEADERS },
      );
      expect(seen.ok()).toBe(true);
      await card.getByRole("button", { name: "Copy and open" }).click();
      await expect(card.getByText(/changed since the desk heard you/)).toBeVisible();
      expect(await page.evaluate(() => globalThis.__mcSessions?.opened ?? [])).toEqual([]);
      await page.screenshot({
        path: path.join(SHOTS, `changed-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
    });
  }
}

test("Cancel drops a waiting reply, and a second reply within 10 s is rate limited", async ({ page }) => {
  test.slow();
  await openApp(page, { viewport: { width: 1280, height: 900 } });
  await pairAndRaise(page);
  expect(await demo(page, "desk-reply", { text: TEXT })).toMatchObject({ result: "done" });
  expect(await demo(page, "desk-reply", { text: TEXT })).toMatchObject({ status: 429 }); // within 10 s: rate limited
  const card = page.getByRole("dialog", { name: "Reply from the desk" });
  await expect(card).toBeVisible(POLL);
  await card.getByRole("button", { name: "Cancel" }).click();
  await expect(card).toBeHidden();
  const opened = await page.evaluate(() => globalThis.__mcSessions?.opened ?? []);
  expect(opened).toEqual([]);
});
