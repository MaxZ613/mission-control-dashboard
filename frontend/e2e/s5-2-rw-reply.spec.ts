import path from "node:path";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { enrolDemoHello, pairDeskWithHello, resetDemoHello } from "./helpers/hello";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 RW against the demo server.
// Part 1 (RP2): a desk reply waits (POST /api/demo/agents/desk-reply stands in for the desk's signed call, as in RP's
// spec). While the window is elsewhere the app records one notification (the browser stand-in, globalThis.__mcToasts:
// never an OS toast) with fixed words; when the page gains focus, the card's "Copy and open" is the focused element, and
// Enter copies the reply (the browser clipboard) and opens the session (the stand-in, globalThis.__mcSessions). Headless
// Chromium always reports the page as focused, so "the window is elsewhere" and "the window gains focus" are staged in
// the page: document.hasFocus answers false, then true with the window's own focus event (what the WebView sends when
// the user Alt-Tabs back or clicks the notification).
// Part 2 (VP+): the Needs you row's "Needs approval" pill and "Snooze" never overlap at 360 px (bounding boxes); the
// screen check's shots of the card focused, Running now while warming up, and that row, at 1280 and 360 px, both themes.

const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const POLL = { timeout: 30_000 }; // the attention answer is polled every 15 s
const TEXT = "Synthetic reply: yes, go ahead with option 2";
const SHOTS = shotsDir("s5-2-rw");

async function demo(page: Page, route: string, data?: unknown) {
  const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/${route}`, {
    headers: DEMO_HEADERS,
    ...(data === undefined ? {} : { data }),
  });
  expect(answer.ok()).toBe(true);
  return (await answer.json()) as { status?: number; result?: string; reason?: string };
}

/** The window loses the focus (as when the user is in another app): document.hasFocus says no, and blur fires. */
async function leaveWindow(page: Page) {
  await page.evaluate(() => {
    Object.defineProperty(document, "hasFocus", { configurable: true, value: () => false });
    window.dispatchEvent(new FocusEvent("blur"));
  });
}

/** The window gains the focus by the user's own action (Alt-Tab back, a click on it or on the notification). */
async function returnToWindow(page: Page) {
  await page.evaluate(() => {
    Object.defineProperty(document, "hasFocus", { configurable: true, value: () => true });
    window.dispatchEvent(new FocusEvent("focus"));
  });
}

const toasts = (page: Page) =>
  page.evaluate(() => (globalThis.__mcToasts?.shown ?? []).map((t) => ({ ...t })));
/** The reply notifications (its fixed id, 4: other toasts, such as the raised turn's "finished", are not this step's). */
const replyToasts = async (page: Page) => (await toasts(page)).filter((t) => t.id === 4);

async function openAgentsPage(page: Page, width: number) {
  if (width <= 720) {
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: /^Agents/ }).click();
  } else
    await page
      .getByRole("navigation", { name: "Main" })
      .getByRole("button", { name: /^Agents/ })
      .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
  await resetDemoHello(request);
});

for (const width of [1280, 360] as const) {
  test(`a reply waits while the window is elsewhere: one fixed-words notification, no focus moved; the window gaining focus focuses Copy and open, and Enter copies and opens (${String(width)} px)`, async ({
    page,
    context,
  }) => {
    test.slow(); // it waits for the attention poll
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: APP_ORIGIN });
    await openApp(page, { viewport: { width, height: 900 } });
    expect(await page.evaluate(() => window.innerWidth)).toBe(width); // really that wide
    await enrolDemoHello(page);
    await pairDeskWithHello(page);
    await demo(page, "raise-b4?kind=finished");
    await page.keyboard.press("Escape");
    await leaveWindow(page);
    expect(await replyToasts(page)).toEqual([]);

    expect(await demo(page, "desk-reply", { text: TEXT })).toMatchObject({ reason: "waiting" });
    const card = page.getByRole("dialog", { name: "Reply from the desk" });
    await expect(card).toBeVisible(POLL);
    const button = card.getByRole("button", { name: "Copy and open" });
    // the notification: one, fixed words, never the reply nor the session's name
    await expect.poll(() => replyToasts(page), POLL).toHaveLength(1);
    const [notice] = await replyToasts(page);
    expect(notice?.title).toBe("A reply is waiting: open Mission Control");
    expect(notice?.body).toBe("Mission Control · Desk");
    expect(JSON.stringify(notice)).not.toMatch(/DemoProject/);
    expect(JSON.stringify(await toasts(page))).not.toContain("Synthetic"); // no toast at all carries the words
    // the reply arriving moved no focus
    await page.waitForTimeout(300);
    await expect(button).not.toBeFocused();

    // the user comes back (Alt-Tab or the notification): Copy and open is the focused element
    await returnToWindow(page);
    await expect(button).toBeFocused();
    await page.screenshot({
      path: path.join(SHOTS, `focused-dark-${String(width)}.png`),
      animations: "disabled",
    });
    // still nothing copied, opened or noticed again
    expect(await page.evaluate(() => globalThis.__mcSessions?.opened ?? [])).toEqual([]);
    expect(await replyToasts(page)).toHaveLength(1);

    // Enter is the same tap: re-checked in the collector, copied, opened
    await page.keyboard.press("Enter");
    await expect(card.getByText(/^Copied\./)).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(TEXT);
    const opened = await page.evaluate(() => globalThis.__mcSessions?.opened ?? []);
    expect(opened.length).toBe(1);
    expect(opened[0]).toMatch(/^local_[0-9a-f-]{36}$/);
    // a click on the notification (the stand-in's "click") changes no page: the card stays where it is
    await page.evaluate(() => {
      globalThis.__mcToasts?.click(4);
    });
    await expect(card).toBeVisible();
  });
}

test("a reply that arrives while the window is in front sends no notification and takes no focus", async ({
  page,
}) => {
  test.slow();
  await openApp(page, { viewport: { width: 1280, height: 900 } });
  await enrolDemoHello(page);
  await pairDeskWithHello(page);
  await demo(page, "raise-b4?kind=finished");
  await page.keyboard.press("Escape");
  await returnToWindow(page); // (the window in front, before the reply)
  expect(await demo(page, "desk-reply", { text: TEXT })).toMatchObject({ reason: "waiting" });
  const card = page.getByRole("dialog", { name: "Reply from the desk" });
  await expect(card).toBeVisible(POLL);
  await page.waitForTimeout(500);
  expect(await replyToasts(page)).toEqual([]);
  await expect(card.getByRole("button", { name: "Copy and open" })).not.toBeFocused();
});

/* --- Part 2: the Needs you row at narrow widths ---------------------------------------------------------------------- */

/** True when two boxes overlap by more than a pixel. */
function overlaps(
  a: { x: number; y: number; width: number; height: number },
  b: { x: number; y: number; width: number; height: number },
): boolean {
  return (
    a.x + 1 < b.x + b.width && b.x + 1 < a.x + a.width && a.y + 1 < b.y + b.height && b.y + 1 < a.y + a.height
  );
}

async function boxesOf(row: Locator) {
  const pill = await row.getByText("Needs approval").boundingBox();
  const snooze = await row.getByRole("button", { name: /^Snooze/ }).boundingBox();
  const rowBox = await row.boundingBox();
  return { pill, snooze, rowBox };
}

for (const width of [1280, 360, 320] as const) {
  test(`"Needs approval" and "Snooze" never overlap, and stay inside their row (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { viewport: { width, height: 900 } });
    expect(await page.evaluate(() => window.innerWidth)).toBe(width);
    await demo(page, "raise?count=2&kind=approval");
    await openAgentsPage(page, width);
    const needs = page.getByRole("list", { name: "Needs attention, oldest first" });
    const rows = needs.locator("li").filter({ hasText: "Needs approval" });
    await expect(rows.first()).toBeVisible(POLL);
    const count = await rows.count();
    expect(count).toBeGreaterThan(0);
    for (let i = 0; i < count; i += 1) {
      const { pill, snooze, rowBox } = await boxesOf(rows.nth(i));
      expect(pill).not.toBeNull();
      expect(snooze).not.toBeNull();
      expect(rowBox).not.toBeNull();
      if (pill === null || snooze === null || rowBox === null) return;
      expect(overlaps(pill, snooze)).toBe(false);
      for (const box of [pill, snooze]) {
        expect(box.x).toBeGreaterThanOrEqual(rowBox.x - 1);
        expect(box.x + box.width).toBeLessThanOrEqual(rowBox.x + rowBox.width + 1);
      }
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)).toBe(
      false,
    );
  });
}

/* --- the screen check (CLAUDE.md §3) --------------------------------------------------------------------------------- */

for (const theme of ["dark", "light"] as const) {
  for (const width of [1280, 360] as const) {
    test(`screen check: the reply card focused, and the Needs you row (${theme}, ${String(width)} px)`, async ({
      page,
    }) => {
      test.slow();
      await openApp(page, { theme, viewport: { width, height: 900 } });
      await demo(page, "raise?count=2&kind=approval");
      await openAgentsPage(page, width);
      const needs = page.getByRole("region", { name: "Needs you" });
      await expect(needs.getByText("Needs approval").first()).toBeVisible(POLL);
      await needs.screenshot({
        path: path.join(SHOTS, `needs-${theme}-${String(width)}.png`),
        animations: "disabled",
      });

      await enrolDemoHello(page);
      await pairDeskWithHello(page);
      await demo(page, "raise-b4?kind=finished");
      await page.keyboard.press("Escape");
      await leaveWindow(page);
      expect(await demo(page, "desk-reply", { text: TEXT })).toMatchObject({ reason: "waiting" });
      const card = page.getByRole("dialog", { name: "Reply from the desk" });
      await expect(card).toBeVisible(POLL);
      await returnToWindow(page);
      await expect(card.getByRole("button", { name: "Copy and open" })).toBeFocused();
      await page.screenshot({
        path: path.join(SHOTS, `card-focused-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
    });

    // Round 2 (the user, 2026-12-01): the test run's hover title, every line with its lead word. The OS draws a title
    // tooltip outside the page, where no screenshot reaches, so the shot draws the same text in a stand-in box under the
    // pill (pre-line, the system's tooltip colours): what is checked is the words, their order and their length.
    test(`screen check: the test run's hover title, one lead word per line (${theme}, ${String(width)} px)`, async ({
      page,
    }) => {
      await openApp(page, { theme, viewport: { width, height: 900 } });
      expect(await page.evaluate(() => window.innerWidth)).toBe(width);
      await demo(page, "raise-b4?kind=bg-progress"); // counts, its own pace and a full suite's history
      await openAgentsPage(page, width);
      const pill = page.getByRole("tree", { name: "Live agents" }).locator('[data-background="tests"]');
      await expect(pill).toHaveCount(1);
      const lines = ((await pill.getAttribute("title")) ?? "").split("\n");
      const leads = lines.map((l) => /^[A-Z][a-z]+(?: [a-z]+)?:/.exec(l)?.[0] ?? null);
      expect(leads).toEqual([
        "Status:",
        "Run:",
        "Expected:",
        "Progress:",
        "Time left:",
        "Usual time:",
        "Recent runs:",
      ]);
      expect(lines[1]).toMatch(/^Run: Full suite, /);
      expect(lines[5]).toMatch(/ min for a full suite here \(last \d runs\)$/);
      await pill.scrollIntoViewIfNeeded();
      await pill.evaluate((el, text) => {
        const box = el.getBoundingClientRect();
        const tip = document.createElement("div");
        tip.setAttribute("data-shot-tooltip", "");
        tip.textContent = text;
        Object.assign(tip.style, {
          position: "fixed",
          left: `${String(Math.max(8, Math.min(box.left, window.innerWidth - 440)))}px`,
          top: `${String(box.bottom + 6)}px`,
          maxWidth: "min(420px, calc(100vw - 16px))",
          whiteSpace: "pre-line",
          font: "12px system-ui, sans-serif",
          lineHeight: "1.45",
          padding: "6px 8px",
          background: "InfoBackground",
          color: "InfoText",
          border: "1px solid GrayText",
          zIndex: "2147483647",
        });
        document.body.append(tip);
      }, lines.join("\n"));
      const tip = page.locator("[data-shot-tooltip]");
      const tipBox = await tip.boundingBox();
      expect(tipBox).not.toBeNull();
      if (tipBox !== null) expect(tipBox.x + tipBox.width).toBeLessThanOrEqual(width); // nothing clipped at 360
      await page.screenshot({
        path: path.join(SHOTS, `hover-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
    });
  }
}
