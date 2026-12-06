import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.1 C8 on the demo server: the quick launch pad, AI spend and limits, and the overnight report. First each is
// added to a layout through the Add widget picker and read in its first state; then a saved layout holds the three with
// their card settings (two saved jobs and one no longer offered, a tiny daily limit, the 18:00 start) on a busy night
// (the demo's planted job runs, some failed; the demo loops, two waiting for an OK). The pad's button opens the job form
// and its Review reaches the Hello summary, which is cancelled: nothing is ever approved or started here.
const SHOTS = shotsDir("s5-c8");
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

interface Doc {
  version: 2;
  active: string | null;
  layouts: { id: string; name: string; hint: string; items: unknown[] }[];
}
const EMPTY: Doc = { version: 2, active: null, layouts: [] };
const NIGHT: Doc = {
  version: 2,
  active: "night",
  layouts: [
    {
      id: "night",
      name: "Morning check",
      hint: "Yours",
      items: [
        {
          id: "pad-1",
          widget: "quick-launch",
          x: 0,
          y: 0,
          w: 4,
          h: 3,
          settings: {
            job1: "soak",
            job2: "full-tests",
            job3: "release-checks",
            job4: "",
            job5: "",
            job6: "",
          },
        },
        {
          id: "spend-1",
          widget: "ai-spend",
          x: 4,
          y: 0,
          w: 4,
          h: 4,
          settings: { daily: 0.01, weekly: 100000 },
        },
        { id: "night-1", widget: "overnight-report", x: 8, y: 0, w: 4, h: 4, settings: { since_hour: "18" } },
      ],
    },
  ],
};

async function putLayouts(request: APIRequestContext, document: Doc): Promise<void> {
  const response = await request.put(`${DEMO_URL}/api/layouts`, { headers: HEADERS, data: document });
  expect(response.ok()).toBe(true);
}

const pad = (page: Page) => page.getByRole("region", { name: "Quick launch pad" });
const spend = (page: Page) => page.getByRole("region", { name: "AI spend and limits" });
const night = (page: Page) => page.getByRole("region", { name: "Overnight report" });

async function axe(page: Page) {
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

test.afterEach(async ({ request }) => {
  await putLayouts(request, EMPTY);
  expect((await request.post(`${DEMO_URL}/api/demo/agents/reset-launches`, { headers: HEADERS })).ok()).toBe(
    true,
  );
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
});

test("each widget is added from the picker and reads its first state", async ({ page }) => {
  await openApp(page, { theme: "dark" });
  await page.getByRole("button", { name: "Edit layout" }).click();
  for (const title of ["Quick launch pad", "AI spend and limits", "Overnight report"]) {
    await page.getByRole("button", { name: "Add widget" }).click();
    const picker = page.getByRole("dialog", { name: "Add a widget" });
    await picker.getByRole("searchbox", { name: "Search widgets" }).fill(title);
    await picker.getByRole("button", { name: new RegExp(`^${title}`) }).click();
    await expect(picker).toHaveCount(0);
  }
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByRole("button", { name: "Edit layout" })).toBeVisible();

  await expect(pad(page).getByText("No buttons yet")).toBeVisible(); // wi-h2: the empty state's new line
  await expect(spend(page).getByRole("region", { name: "Today" })).toBeVisible();
  await expect(spend(page).getByRole("region", { name: "Last 7 days" })).toBeVisible();
  await expect(spend(page).getByText(/Limits are saved with this card/)).toBeVisible();
  await expect(night(page).getByText("Since 18:00 yesterday")).toBeVisible();
  await night(page).getByRole("button", { name: "In words" }).click(); // wi-h2: the sentences sit in a fold
  await expect(night(page).getByRole("list", { name: "Overnight report" }).getByRole("listitem")).toHaveCount(
    5,
  );
  await shot(page, "added-from-picker");
});

test("a busy night: the three cards with their settings, the Hello path, privacy, and where a line goes", async ({
  page,
  request,
}) => {
  test.slow();
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
  // the demo Hello key and approved launch settings, as a real user has them (the job form's Review needs both)
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
  await approveLaunchSettings(page);
  expect((await request.post(`${DEMO_URL}/api/demo/agents/plant-jobs`, { headers: HEADERS })).ok()).toBe(
    true,
  );

  await putLayouts(request, NIGHT);
  await openApp(page, { theme: "dark", keepSaved: true });
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Morning check");

  // the pad: two saved jobs, and one the launcher no longer offers, greyed with one line
  await expect(pad(page).getByRole("button", { name: "Real-agent soak" })).toBeEnabled();
  await expect(pad(page).getByRole("button", { name: "Full test run" })).toBeEnabled();
  await expect(pad(page).getByRole("button", { name: "Saved job not found" })).toBeDisabled();
  await expect(
    pad(page).getByText("No longer offered: pick another job in this card's settings."),
  ).toBeVisible();

  // AI spend: a $0.01 daily limit is passed; the 7-day limit is far away
  const today = spend(page).getByRole("region", { name: "Today" });
  await expect(today.getByText(/ of \$0\.01 today: over your limit\.$/)).toBeVisible();
  await expect(
    spend(page)
      .getByRole("region", { name: "Last 7 days" })
      .getByText(/ of \$100,000 in the last 7 days: under your limit/),
  ).toBeVisible();
  await expect(spend(page).getByText(/^Running loops: \$\d+\.\d\d spent since they started/)).toBeVisible();

  // the overnight report: the planted job runs (a soak and a restart failed), the loops waiting, what waits in Needs you
  await night(page).getByRole("button", { name: "In words" }).click(); // wi-h2: the sentences sit in a fold
  const report = night(page).getByRole("list", { name: "Overnight report" });
  await expect(report.getByText(/^Saved jobs: \d+ ran \(.*\d+ failed.*\)\.$/)).toBeVisible();
  await expect(
    report.getByText(/^Loops right now: \d+ running, \d+ tries done; \d+ loops? waits? for your OK\.$/),
  ).toBeVisible();
  await expect(
    report.getByText(/^(Waiting on you: \d+ in Needs you\.|Nothing waits on you\.)$/),
  ).toBeVisible();
  await expect(report.getByText(/^Test runs: /)).toBeVisible();
  await shot(page, "busy-night-dark");
  await axe(page);

  // the pad's button: the job form on that job, then Review, then the Hello summary; cancelled, nothing approved
  await pad(page).getByRole("button", { name: "Real-agent soak" }).click();
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  await expect(dialog.getByRole("radio", { name: "Real-agent soak" })).toBeChecked();
  await dialog.getByRole("button", { name: "Review the job" }).click();
  const hello = page.getByRole("dialog", { name: "Start Real-agent soak?" });
  await expect(hello.getByRole("button", { name: "Approve with Windows Hello" })).toBeVisible();
  await shot(page, "pad-hello-summary");
  await hello.getByRole("button", { name: "Cancel" }).click();
  await expect(hello).toHaveCount(0);
  await page.getByRole("dialog", { name: "Saved jobs" }).getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // privacy: semi and full leak nothing; at full the spend card says "amount hidden" and gives no limit state
  await setPrivacy(page, "semi");
  await expectNoPrivateText(page, "semi");
  await setPrivacy(page, "full");
  await expect(today).not.toContainText(/limit/);
  await expect(today.getByText("amount hidden")).toBeVisible();
  await expect(spend(page)).not.toContainText(/\$\d/);
  await expectNoPrivateText(page, "full");
  await shot(page, "busy-night-full");
  await setPrivacy(page, "off");

  // light theme
  await openApp(page, { theme: "light", keepSaved: true });
  await night(page).getByRole("button", { name: "In words" }).click(); // wi-h2: the fold starts closed again
  await expect(report.getByText(/^Saved jobs: /)).toBeVisible();
  await expect(today.getByText(/over your limit/)).toBeVisible();
  await shot(page, "busy-night-light");
  await axe(page);

  // a line opens its page: with no Agents page opener from the shell yet, the Agents grid layout
  await report.getByRole("button", { name: /^Saved jobs:/ }).click();
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
});
