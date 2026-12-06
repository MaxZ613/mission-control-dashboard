import path from "node:path";
import { expect, test } from "@playwright/test";
import { connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Widget improvements W0 and P0 (docs/briefs/wi-a-gcp-projects.md): the Overview and Focus presets without the GCP usage
// card, in both themes at the three review widths; the removed route is a 404; the projects list answers from the demo's
// two temp repos, with no path in it.
const SHOTS = shotsDir("wi-a");
const WIDTHS = [1440, 1100, 720] as const;
const CARDS = { overview: 8, focus: 4 } as const; // wi-c: Git on Overview; wi-e and wi-d: Stage progress and Build and test health on Focus

for (const theme of ["dark", "light"] as const) {
  for (const layout of ["overview", "focus"] as const) {
    for (const width of WIDTHS) {
      test(`${layout} (${theme}, ${String(width)} px): no GCP card, no placeholder, every source live`, async ({
        page,
      }) => {
        await openApp(page, { layout, theme, viewport: { width, height: 1000 } });
        await expect(connectionPill(page)).toHaveText("All sources live");
        await expect(page.locator("[data-widget]")).toHaveCount(CARDS[layout]);
        await expect(page.locator('[data-widget="gcp"]')).toHaveCount(0);
        await expect(page.getByText("Widget not available")).toHaveCount(0);
        await expect(page.getByRole("heading", { name: "GCP usage" })).toHaveCount(0);
        await page.screenshot({
          path: path.join(SHOTS, `${layout}-${theme}-${String(width)}.png`),
          fullPage: true,
        });
      });
    }
  }
}

test("the removed GCP route is an ordinary 404, and the projects list names the demo repos without a path", async ({
  request,
}) => {
  const gone = await request.get(`${DEMO_URL}/api/gcp-usage`, { headers: ONE_SHOT });
  expect(gone.status()).toBe(404);
  expect(await gone.json()).toEqual({ detail: { message: "Not Found", error: "not found" } });
  const health = (await (await request.get(`${DEMO_URL}/api/health`, { headers: ONE_SHOT })).json()) as {
    caches: Record<string, unknown>;
  };
  expect(Object.keys(health.caches).sort()).toEqual(["finance", "git", "hn", "news", "system", "weather"]); // wi-c: git
  expect(health).not.toHaveProperty("gcp");
  const answer = await request.get(`${DEMO_URL}/api/projects`, { headers: ONE_SHOT });
  const body = (await answer.json()) as { projects: { id: string; name: string }[]; available: boolean };
  expect(body.available).toBe(true);
  expect(body.projects.map((p) => p.name)).toEqual(["Mission Control (demo)", "Website (demo)"]);
  expect(body.projects.every((p) => Object.keys(p).sort().join() === "id,name")).toBe(true);
  expect(await answer.text()).not.toMatch(/dashboard-demo-|\\\\|[A-Z]:\//);
});
