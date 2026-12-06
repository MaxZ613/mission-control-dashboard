import { execFileSync } from "node:child_process";
import { expect, type Page } from "@playwright/test";
import { findPython, repoRoot } from "../../scripts/lib.mjs";

export type Level = "off" | "semi" | "full";
const LEVELS: readonly Level[] = ["off", "semi", "full"];

export interface PrivateData {
  /** `PRIVATE_STRINGS`: deadline and archived task names, log words, the demo repo names, their branches and PR titles (wi-c),
   * the finance names. */
  strings: string[];
  /** `PRIVATE_SYMBOLS`: the tickers. */
  symbols: string[];
  /** `SEMIPRIVATE_ALIASES`: the deadline aliases (shown at semi, as V1 does; masked at full). */
  aliases: string[];
}

let cached: PrivateData | undefined;

/**
 * The demo server's known private values, read from `tools/demo_server.py` itself (so the scan follows the demo data):
 * Python in isolated mode (`-I`), run from the repo root.
 */
export function privateData(): PrivateData {
  if (cached !== undefined) return cached;
  const code =
    "import json,sys; sys.path.insert(0,'tools'); import demo_server as d; " +
    "print(json.dumps({'strings': list(d.PRIVATE_STRINGS), 'symbols': list(d.PRIVATE_SYMBOLS), 'aliases': list(d.SEMIPRIVATE_ALIASES)}))";
  const out = execFileSync(findPython().path, ["-I", "-c", code], { cwd: repoRoot, encoding: "utf8" });
  const json = out.trim().split(/\r?\n/).at(-1) ?? "{}"; // the import may print; the last line is the JSON
  cached = JSON.parse(json) as PrivateData;
  return cached;
}

/** What must not appear at `level`: names, symbols and the like from semi on; the aliases too at full. */
export function forbiddenAt(level: Level, data: PrivateData = privateData()): string[] {
  if (level === "off") return [];
  return level === "semi"
    ? [...data.strings, ...data.symbols]
    : [...data.strings, ...data.symbols, ...data.aliases];
}

/**
 * Every place text can be read in the page: the whole document's text (hidden elements included, the <title> too) and
 * every attribute value of every element (`title`, `aria-label`, `alt`, `data-*`, ...). Returns the forbidden strings
 * found, each with where it was found.
 */
export async function findLeaks(page: Page, forbidden: readonly string[]): Promise<string[]> {
  return page.evaluate((needles) => {
    const found: string[] = [];
    const text = document.documentElement.textContent;
    for (const needle of needles) if (text.includes(needle)) found.push(`text: ${needle}`);
    for (const element of document.querySelectorAll("*")) {
      for (const attribute of element.attributes) {
        for (const needle of needles) {
          if (attribute.value.includes(needle)) {
            found.push(`${element.tagName.toLowerCase()}[${attribute.name}]: ${needle}`);
          }
        }
      }
    }
    return found;
  }, forbidden);
}

/** Fails if any private string of the demo server is in the page's text or in any attribute at `level`. */
export async function expectNoPrivateText(page: Page, level: Level): Promise<void> {
  expect(await findLeaks(page, forbiddenAt(level))).toEqual([]);
}

/** Presses the header's privacy button until it reads `level` (off → semi → full → off). */
export async function setPrivacy(page: Page, level: Level): Promise<void> {
  const button = page.getByRole("button", { name: /^Privacy:/ });
  for (let i = 0; i < LEVELS.length; i++) {
    if ((await button.textContent())?.trim() === `Privacy: ${level}`) return;
    await button.click();
  }
  await expect(button).toHaveText(`Privacy: ${level}`);
}
