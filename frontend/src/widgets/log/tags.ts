export type TagTone = "accent" | "accent2" | "amber" | "red" | "green" | "muted";

const TONES: Readonly<Record<string, TagTone>> = {
  CLAUDE: "accent",
  DASHBOARD: "accent",
  PIPELINE: "accent2",
  INFO: "accent2",
  WARN: "amber",
  WARNING: "amber",
  ERROR: "red",
  FAIL: "red",
  FAILED: "red",
  OK: "green",
  STREAM: "green",
  SUCCESS: "green",
};

/** The colour of a log tag (case-insensitive); anything not in the table is muted. */
export function tagTone(tag: string): TagTone {
  return Object.hasOwn(TONES, tag.toUpperCase()) ? (TONES[tag.toUpperCase()] ?? "muted") : "muted";
}

/** V1's privacy rule for a line that does not match the prefix format: every letter and digit becomes a block. */
export function maskLetters(text: string): string {
  return text.replace(/[\p{L}\p{N}]/gu, "█");
}

/** True when the scroll box is within a few pixels of its bottom, so new lines should keep it pinned there. */
export function atBottom(box: Pick<HTMLElement, "scrollHeight" | "scrollTop" | "clientHeight">): boolean {
  return box.scrollHeight - box.scrollTop - box.clientHeight <= 4;
}
