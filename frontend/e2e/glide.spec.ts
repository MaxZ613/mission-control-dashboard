import { expect, test } from "@playwright/test";
import { openApp } from "./helpers/app";

// Number glide (F5 scope addition): the digits move, but no intermediate frame ever reaches an aria-label.
test("a changing value glides on screen without flashing intermediate numbers into an aria-label", async ({
  page,
}) => {
  await openApp(page);
  const system = page.getByRole("region", { name: "System" });
  await expect(system.getByRole("img", { name: /^CPU \d+ percent$/ })).toBeVisible();
  // Record every aria-label change of the System panel and every change of the ring texts, with times.
  await page.evaluate(() => {
    const w = window as unknown as { __labels: [string, number][]; __texts: [string, number][] };
    w.__labels = [];
    w.__texts = [];
    const panel = [...document.querySelectorAll("section")].find(
      (s) => s.querySelector("h2")?.textContent === "System",
    );
    if (panel === undefined) throw new Error("no System panel");
    new MutationObserver((records) => {
      for (const r of records) {
        if (r.type === "attributes" && r.attributeName === "aria-label")
          w.__labels.push([(r.target as Element).getAttribute("aria-label") ?? "", performance.now()]);
        if (r.type === "characterData" || r.type === "childList")
          w.__texts.push([panel.textContent, performance.now()]);
      }
    }).observe(panel, {
      subtree: true,
      attributes: true,
      attributeFilter: ["aria-label"],
      characterData: true,
      childList: true,
    });
  });
  await page.waitForTimeout(8000); // the demo's CPU moves every second
  const { labels, texts } = await page.evaluate(() => {
    const w = window as unknown as { __labels: [string, number][]; __texts: [string, number][] };
    return { labels: w.__labels, texts: w.__texts };
  });
  // A label changes at most once per data update (about every second): never a burst of animation frames.
  const byRing = new Map<string, number[]>();
  for (const [label, t] of labels)
    byRing.set(label.split(" ")[0] ?? "", [...(byRing.get(label.split(" ")[0] ?? "") ?? []), t]);
  for (const times of byRing.values())
    for (let i = 1; i < times.length; i++) expect((times[i] ?? 0) - (times[i - 1] ?? 0)).toBeGreaterThan(300);
  // The visible text moves a lot more often than the labels do (the glide), and only to whole percentages.
  expect(texts.length).toBeGreaterThan(labels.length);
  for (const [label] of labels)
    expect(label).toMatch(/^(CPU|Memory|Disk) \d+ percent$|^(Network|Disk I\/O) /);
});
