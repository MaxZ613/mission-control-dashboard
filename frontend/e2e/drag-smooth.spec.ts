import { expect, test } from "@playwright/test";
import { openApp } from "./helpers/app";

// The held card must follow the pointer frame by frame, not jump a column at a time (react-grid-layout only redraws on
// layout changes; LiveGridLayout redraws each frame while dragging). User report, 2026-11-15.
test("a dragged card follows the pointer in small steps, not column jumps", async ({ page }) => {
  await openApp(page, { viewport: { width: 1440, height: 1000 } });
  await page.keyboard.press("e");
  const grip = page.getByRole("button", { name: "Move System", exact: true });
  await expect(grip).toBeVisible();
  await expect.poll(async () => (await grip.boundingBox())?.x).toBe((await grip.boundingBox())?.x); // standing still
  const b = await grip.boundingBox();
  if (b === null) throw new Error("no grip");
  const sx = b.x + b.width / 2;
  const sy = b.y + b.height / 2;
  await page.evaluate(() => {
    const w = window as unknown as { xs: number[] };
    w.xs = [];
    const cell = document.querySelector<HTMLElement>('[data-widget="system"]');
    const tick = () => {
      const m = /translate\((-?[\d.]+)px/.exec(cell?.style.transform ?? "");
      w.xs.push(Number(m?.[1] ?? "0"));
      if (w.xs.length < 600) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
  await page.mouse.move(sx, sy);
  await page.mouse.down();
  for (let i = 1; i <= 60; i += 1) {
    await page.mouse.move(sx + i * 5, sy);
    await page.waitForTimeout(16);
  }
  const xs = await page.evaluate(() => (window as unknown as { xs: number[] }).xs);
  await page.mouse.up();
  const steps = xs
    .slice(1)
    .map((x, i) => Math.abs(x - (xs[i] ?? 0)))
    .filter((d) => d > 0);
  expect(steps.length).toBeGreaterThan(30); // it moved many times, not a handful of jumps
  expect(Math.max(...steps)).toBeLessThan(30); // and never by a whole column (about 95 px)
});
