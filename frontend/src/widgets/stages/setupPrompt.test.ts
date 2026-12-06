import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  CONVENTIONS_DOC,
  PROMPT_CLOSING,
  PROMPT_OPENING,
  PROMPT_PROGRESS,
  PROMPT_RECORD,
  setupPrompt,
  type SetupMissing,
} from "./setupPrompt";

const DOC_PATH = path.join(process.cwd(), "..", "docs", "dashboard-conventions.md");
/** The public copy leaves the conventions doc out (it names the author's own folder): the three tests that read it
 * skip there. In the private repository it is always present (tests/test_needs.py pins that). */
const NO_DOC = !existsSync(DOC_PATH);
const needsDoc = it.skipIf(NO_DOC);
/** How the doc names its own absolute path (the author's checkout): a drive letter up to \docs\dashboard-conventions.md. */
const DOC_OWN_PATH = /[A-Z]:\\[^\n]*?\\docs\\dashboard-conventions\.md/g;

/** Section 3's ```text blocks of the conventions doc, in order (Vitest runs from frontend/), with CRLF made LF. The doc
 * names its path on the author's machine; the prompt names this checkout's, so that path is swapped in first. */
function docBlocks(): string[] {
  const doc = readFileSync(DOC_PATH, "utf8")
    .replace(/\r\n/g, "\n")
    .replace(DOC_OWN_PATH, () => CONVENTIONS_DOC);
  const section = doc.split(/^## /m).find((part) => part.startsWith("3. "));
  if (section === undefined) throw new Error("docs/dashboard-conventions.md has no section 3");
  return [...section.matchAll(/^```text\n([\s\S]*?)\n```$/gm)].map((match) => match[1] ?? "");
}

describe("the setup prompt (drift guard)", () => {
  needsDoc(
    "has exactly section 3's four text blocks of docs/dashboard-conventions.md: when the doc changes, update setupPrompt.ts",
    () => {
      expect(docBlocks()).toEqual([PROMPT_OPENING, PROMPT_PROGRESS, PROMPT_RECORD, PROMPT_CLOSING]);
    },
  );

  needsDoc("the doc's own reading (all four blocks, a line break apart) is the prompt for both files", () => {
    expect(setupPrompt("both")).toBe(docBlocks().join("\n"));
  });

  it.each<[SetupMissing, readonly string[]]>([
    ["progress", [PROMPT_OPENING, PROMPT_PROGRESS, PROMPT_CLOSING]],
    ["record", [PROMPT_OPENING, PROMPT_RECORD, PROMPT_CLOSING]],
    ["both", [PROMPT_OPENING, PROMPT_PROGRESS, PROMPT_RECORD, PROMPT_CLOSING]],
  ])("asks only for what is missing: %s", (missing, blocks) => {
    const prompt = setupPrompt(missing);
    expect(prompt).toBe(blocks.join("\n"));
    expect(prompt.includes("docs/progress.md")).toBe(missing !== "record");
    expect(prompt.includes(".mc/")).toBe(missing !== "progress");
    expect(prompt.includes("pytest")).toBe(missing !== "progress");
  });

  it("bakes in this checkout's own path to the conventions doc, not a fixed account's folder", () => {
    expect(CONVENTIONS_DOC).toBe(DOC_PATH);
    expect(CONVENTIONS_DOC.endsWith(path.join("docs", "dashboard-conventions.md"))).toBe(true);
  });

  needsDoc(
    "the doc's opening block names one absolute path, the one the guard swaps for this checkout's",
    () => {
      const raw = readFileSync(DOC_PATH, "utf8");
      const section = raw.split(/^## /m).find((part) => part.startsWith("3. ")) ?? "";
      expect(section.match(DOC_OWN_PATH)).toHaveLength(1);
    },
  );

  it("names no repo or project of the user's, only the conventions doc's own path", () => {
    for (const missing of ["progress", "record", "both"] as const) {
      const prompt = setupPrompt(missing);
      expect(prompt).toMatch(/^Set this repo up for my Mission Control dashboard/);
      expect(prompt.split(CONVENTIONS_DOC)).toHaveLength(2);
      expect(prompt.split("\n")[1]).toBe(`${CONVENTIONS_DOC} (read it first; don't edit it).`);
    }
  });
});
