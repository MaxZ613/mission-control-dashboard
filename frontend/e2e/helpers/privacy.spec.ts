import { expect, test } from "@playwright/test";
import {
  expectNoPrivateText,
  findLeaks,
  forbiddenAt,
  privateData,
  setPrivacy,
  type PrivateData,
} from "./privacy";

// Tests the helper itself, on tiny fixture pages (no app, no server).
const data: PrivateData = privateData();
const strings = (i: number): string => data.strings[i] ?? "";
const symbols = (i: number): string => data.symbols[i] ?? "";
const alias = data.aliases[0] ?? "";

test("the demo server's private values are read: names, log words, symbols and aliases", () => {
  expect(data.strings).toContain("Demo Secret Task Alpha");
  expect(data.strings).toContain("Confidential-Merger-Memo");
  // wi-c: the git card's repo names, branches and PR titles
  expect(data.strings).toEqual(
    expect.arrayContaining([
      "Mission Control (demo)",
      "feature/demo-widgets",
      "redesign/landing-page",
      "Demo Secret PR Draft Layout",
    ]),
  );
  expect(data.symbols).toEqual(expect.arrayContaining(["VOO", "SCHD"]));
  expect(data.aliases.length).toBeGreaterThan(0);
});

test("what is forbidden grows with the level: nothing at off; aliases only at full", () => {
  expect(forbiddenAt("off")).toEqual([]);
  expect(forbiddenAt("semi")).toContain("VOO");
  expect(forbiddenAt("semi")).not.toContain(alias);
  expect(forbiddenAt("full")).toContain(alias);
});

test("it finds a private string in text, in hidden text, and in any attribute", async ({ page }) => {
  await page.setContent(`
    <h1 title="${strings(0)}">x</h1>
    <p>${symbols(0)} is here</p>
    <p hidden>${strings(1)}</p>
    <button aria-label="${strings(2)}" data-x="${symbols(1)}">b</button>
    <svg><title>${strings(3)}</title></svg>`);
  const leaks = await findLeaks(page, forbiddenAt("semi"));
  expect(leaks).toEqual(
    expect.arrayContaining([
      `h1[title]: ${strings(0)}`,
      `text: ${symbols(0)}`,
      `text: ${strings(1)}`,
      `button[aria-label]: ${strings(2)}`,
      `button[data-x]: ${symbols(1)}`,
      `text: ${strings(3)}`,
    ]),
  );
  await expect(expectNoPrivateText(page, "semi")).rejects.toThrow();
  await expectNoPrivateText(page, "off"); // nothing is forbidden at off
});

test("a clean page passes at every level; an alias leaks only at full", async ({ page }) => {
  await page.setContent(`<p>All sources live</p><span aria-label="hidden">████</span>`);
  for (const level of ["off", "semi", "full"] as const) await expectNoPrivateText(page, level);

  await page.setContent(`<p>${alias}</p>`);
  await expectNoPrivateText(page, "semi");
  await expect(expectNoPrivateText(page, "full")).rejects.toThrow();
});

test("setPrivacy presses the header button until the level is reached, from any level", async ({ page }) => {
  await page.setContent(`
    <button id="b" type="button">Privacy: off</button>
    <script>
      const levels = ["off", "semi", "full"];
      const b = document.getElementById("b");
      b.addEventListener("click", () => {
        const now = b.textContent.replace("Privacy: ", "");
        b.textContent = "Privacy: " + levels[(levels.indexOf(now) + 1) % 3];
      });
    </script>`);
  const button = page.getByRole("button", { name: /^Privacy:/ });
  await setPrivacy(page, "full");
  await expect(button).toHaveText("Privacy: full");
  await setPrivacy(page, "full"); // already there: no click
  await expect(button).toHaveText("Privacy: full");
  await setPrivacy(page, "semi"); // full → off → semi
  await expect(button).toHaveText("Privacy: semi");
  await setPrivacy(page, "off");
  await expect(button).toHaveText("Privacy: off");
});
