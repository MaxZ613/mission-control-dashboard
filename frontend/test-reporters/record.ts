/**
 * The test-run record's writer for the frontend's reporters (widget improvements W3, brief wi-d): the same line format
 * as `tools/test_record_pytest.py`, in `<main checkout>/.mc/test-runs.jsonl`, read by `core/test_health.py`.
 *
 * - Where: the MAIN checkout's root, also for a run inside a worktree. No git is run (wi-common "Safe git": every git
 *   call goes through core/safe_git.py, which Node cannot use): the nearest `.git` above the start folder is read as
 *   files. A `.git` folder is the common dir; a `.git` file names the worktree's git dir, whose `commondir` file names
 *   the common dir. The record goes in the common dir's parent when that is a `.git` folder; otherwise in the nearest
 *   folder holding pytest.ini or package.json.
 * - What: counts and failing test ids only (never output or messages), `dirty: null` (no git runs here, so whether
 *   the tree had uncommitted edits is unknown; the reader then leaves the run out of its cross-run flaky rule), and
 *   Playwright's own retry flakes as `flaky_ids`; one JSON object per line, at most MAX_LINE_BYTES (failed ids, then
 *   flaky ids, are dropped from the end until it fits), ASCII only.
 * - How: one write of one line on a file opened for appending; past ROTATE_BYTES the file is first renamed to
 *   test-runs.1.jsonl (unless that file is under ROTATED_FRESH_MS old: another run just rotated; a failed rename
 *   still appends). Writing never fails a run: at most one warning line on stderr.
 * - The switch (5.2 RD; the same wording heads tools/test_record_pytest.py): MC_TEST_RECORD=1 records wherever the
 *   run is; MC_TEST_RECORD=0 never records; unset (or any other value) records in the main checkout and not in a
 *   linked worktree (its git dir differs from the common dir); if git cannot answer, it records. Read once, at the
 *   start. Here "git" is the same `.git` files `gitDirs` reads for the record's place: none found, or an unreadable
 *   `.git` file, is "cannot answer".
 */
import {
  closeSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  utimesSync,
  writeSync,
} from "node:fs";
import { dirname, isAbsolute, join, resolve } from "node:path";

export const VERSION = 1;
export const RECORD_DIR = ".mc";
export const RECORD_NAME = "test-runs.jsonl";
export const ROTATED_NAME = "test-runs.1.jsonl";
export const MAX_LINE_BYTES = 8 * 1024;
export const ROTATE_BYTES = 1024 * 1024;
export const MAX_FAILED_IDS = 50;
export const MAX_ID_CHARS = 300;
/** A rotated file this new means another run just rotated: do not rotate over it (the pytest plugin's rule). */
export const ROTATED_FRESH_MS = 60_000;
const ROOT_MARKERS = ["pytest.ini", "package.json"];
const SHA = /^[0-9a-f]{40}([0-9a-f]{24})?$/;
const REF = /^refs\/[A-Za-z0-9._/-]+$/;

export type Suite = "pytest" | "vitest" | "playwright";

export interface Counts {
  passed: number;
  failed: number;
  errors: number;
  skipped: number;
}

export interface EndFields extends Counts {
  exit: number;
  cutShort: boolean;
  failedIds: readonly string[];
  /** Tests that failed and then passed on a retry within this run (Playwright). */
  flakyIds?: readonly string[];
}

/** Whether two folders are the same one (case-insensitive on Windows, as its file system is). */
function sameFolder(a: string, b: string): boolean {
  const norm = (path: string) => (process.platform === "win32" ? resolve(path).toLowerCase() : resolve(path));
  return norm(a) === norm(b);
}

/** Whether `start` is in a linked worktree (git dir != common dir), or null when that cannot be read (5.2 RD). */
export function linkedWorktree(start: string): boolean | null {
  try {
    const dirs = gitDirs(start);
    return dirs === null ? null : !sameFolder(dirs.gitDir, dirs.commonDir);
  } catch {
    return null;
  }
}

/** The switch (see the header): "1" on, "0" off, otherwise on unless `start` is in a linked worktree. */
export function enabled(env: NodeJS.ProcessEnv, start: string): boolean {
  const value = env["MC_TEST_RECORD"];
  if (value === "1") return true;
  if (value === "0") return false;
  return linkedWorktree(start) !== true; // null (cannot answer): on, as before RD
}

/** `2026-11-22T10:00:00Z` (whole seconds, UTC), as the pytest plugin writes it. */
export function utcIso(ms: number): string {
  return new Date(Math.floor(ms / 1000) * 1000).toISOString().replace(".000Z", "Z");
}

/** At most MAX_FAILED_IDS ids, each cut to MAX_ID_CHARS characters, in order, no repeats or empty ones. */
export function cappedIds(ids: readonly string[]): string[] {
  const out: string[] = [];
  for (const id of ids) {
    if (id === "") continue;
    const cut = id.slice(0, MAX_ID_CHARS);
    if (!out.includes(cut)) out.push(cut);
    if (out.length >= MAX_FAILED_IDS) break;
  }
  return out;
}

const asciiJson = (value: unknown): string =>
  JSON.stringify(value).replace(
    /[\u007f-￿]/g,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );

/**
 * One record line (compact JSON, ASCII, LF) of at most MAX_LINE_BYTES, or null if it cannot fit. A `failed_ids` field
 * is capped first, then ids are dropped from the end until the line fits. Pure: the reporters' tests call it.
 */
export function buildLine(entry: Readonly<Record<string, unknown>>): string | null {
  const copy: Record<string, unknown> = { ...entry };
  const lists = ["failed_ids", "flaky_ids"].filter((name) => Array.isArray(copy[name]));
  for (const name of lists) copy[name] = cappedIds(copy[name] as string[]);
  for (;;) {
    const line = `${asciiJson(copy)}\n`;
    if (line.length <= MAX_LINE_BYTES) return line;
    const name = lists.find((list) => (copy[list] as string[]).length > 0);
    if (name === undefined) return null;
    copy[name] = (copy[name] as string[]).slice(0, -1);
  }
}

/** The start line. */
export function startEntry(suite: Suite, run: string, startedAt: string): Record<string, unknown> {
  return { v: VERSION, suite, run, event: "start", started_at: startedAt };
}

/** The end line, with the pytest plugin's field names. */
export function endEntry(
  suite: Suite,
  run: string,
  startedAt: string,
  durationS: number,
  fields: EndFields,
  commit: string | null,
): Record<string, unknown> {
  return {
    v: VERSION,
    suite,
    run,
    event: "end",
    started_at: startedAt,
    duration_s: Math.round(Math.max(0, durationS) * 100) / 100,
    passed: fields.passed,
    failed: fields.failed,
    errors: fields.errors,
    skipped: fields.skipped,
    exit: fields.exit,
    cut_short: fields.cutShort,
    commit,
    dirty: null,
    failed_ids: [...fields.failedIds],
    ...(fields.flakyIds === undefined ? {} : { flaky_ids: [...fields.flakyIds] }),
  };
}

const readText = (path: string): string | null => {
  try {
    return readFileSync(path, "utf8");
  } catch {
    return null;
  }
};

const isDir = (path: string): boolean => {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
};

const isFile = (path: string): boolean => {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
};

/** Every folder from `start` up to the filesystem root. */
function ancestors(start: string): string[] {
  const out: string[] = [];
  let folder = resolve(start);
  for (;;) {
    out.push(folder);
    const parent = dirname(folder);
    if (parent === folder) return out;
    folder = parent;
  }
}

export interface GitDirs {
  /** The git dir of the checkout `start` is in (a worktree's own, under the common dir's `worktrees/`). */
  gitDir: string;
  /** The common dir (the main checkout's `.git`). */
  commonDir: string;
}

/** The git dir and the common dir of the checkout `start` is in, read as files (no git runs), or null. */
export function gitDirs(start: string): GitDirs | null {
  for (const folder of ancestors(start)) {
    const dotGit = join(folder, ".git");
    if (isDir(dotGit)) return { gitDir: dotGit, commonDir: dotGit };
    if (!isFile(dotGit)) continue;
    const pointer = /^gitdir:\s*(.+?)\s*$/m.exec(readText(dotGit) ?? "");
    if (pointer?.[1] === undefined) return null;
    const gitDir = resolve(folder, pointer[1]);
    const common = readText(join(gitDir, "commondir"))?.trim();
    return { gitDir, commonDir: common ? resolve(gitDir, common) : gitDir };
  }
  return null;
}

/** The nearest folder (start or above) holding pytest.ini or package.json; `start` if none does. */
export function markerRoot(start: string): string {
  for (const folder of ancestors(start)) {
    if (ROOT_MARKERS.some((name) => isFile(join(folder, name)))) return folder;
  }
  return resolve(start);
}

/** The main checkout's root: the common dir's parent when it is a `.git` folder, else markerRoot(start). */
export function recordRoot(start: string): string {
  const dirs = gitDirs(start);
  if (
    dirs !== null &&
    isAbsolute(dirs.commonDir) &&
    /^\.git$/i.test(dirs.commonDir.split(/[\\/]/).pop() ?? "")
  ) {
    if (isDir(dirs.commonDir)) return dirname(dirs.commonDir);
  }
  return markerRoot(start);
}

/** HEAD's sha in the checkout `start` is in (a worktree's own HEAD), read as files, or null. */
export function headCommit(start: string): string | null {
  const dirs = gitDirs(start);
  if (dirs === null) return null;
  const head = readText(join(dirs.gitDir, "HEAD"))?.trim() ?? "";
  if (SHA.test(head)) return head;
  const ref = /^ref:\s*(\S+)$/.exec(head)?.[1];
  if (ref === undefined || !REF.test(ref) || ref.includes("..")) return null;
  for (const base of [dirs.gitDir, dirs.commonDir]) {
    const sha = readText(join(base, ref))?.trim();
    if (sha !== undefined && SHA.test(sha)) return sha;
  }
  for (const line of (readText(join(dirs.commonDir, "packed-refs")) ?? "").split(/\r?\n/)) {
    const [sha, name] = line.split(" ");
    if (name === ref && sha !== undefined && SHA.test(sha)) return sha;
  }
  return null;
}

/** The rotated file was written in the last ROTATED_FRESH_MS: another run rotated a moment ago. */
function fresh(rotated: string): boolean {
  try {
    return Date.now() - statSync(rotated).mtimeMs < ROTATED_FRESH_MS;
  } catch {
    return false;
  }
}

/** Append `line` to `directory/RECORD_NAME` with ONE write on a file opened for appending; rotate past ROTATE_BYTES.
 * Throws (the caller turns it into one warning). */
export function appendLine(directory: string, line: string): void {
  mkdirSync(directory, { recursive: true });
  const record = join(directory, RECORD_NAME);
  const rotated = join(directory, ROTATED_NAME);
  try {
    // a failed rotation never loses this line: it is appended to the current file anyway
    if (statSync(record).size >= ROTATE_BYTES && !fresh(rotated)) {
      renameSync(record, rotated);
      const now = new Date();
      utimesSync(rotated, now, now); // marks the rotation, so a run rotating at the same moment leaves it alone
    }
  } catch {
    // no record yet, or the rename failed
  }
  const fd = openSync(record, "a");
  try {
    writeSync(fd, line);
  } finally {
    closeSync(fd);
  }
}

/**
 * One run's two lines, for a reporter: `start()` when the run begins, `end(...)` when it is over. On or off by the
 * switch in the header (read once, here). Never throws; one warning line on stderr at most, never a path.
 */
export class RunRecorder {
  readonly on: boolean;
  private directory: string | null = null;
  private startedAt = "";
  private startedMs = 0;
  private warned = false;

  constructor(
    private readonly suite: Suite,
    private readonly start: string,
    private readonly run: string,
    env: NodeJS.ProcessEnv = process.env,
    private readonly now: () => number = Date.now,
  ) {
    this.on = enabled(env, start);
  }

  private write(entry: Record<string, unknown>): void {
    try {
      const line = buildLine(entry);
      if (line === null || this.directory === null) throw new Error("no line");
      appendLine(this.directory, line);
    } catch (error) {
      if (this.warned) return;
      this.warned = true;
      const code = (error as NodeJS.ErrnoException).code;
      process.stderr.write(`test record: not written (${typeof code === "string" ? code : "Error"})\n`);
    }
  }

  begin(): void {
    if (!this.on || this.directory !== null) return;
    this.startedMs = this.now();
    this.startedAt = utcIso(this.startedMs);
    try {
      this.directory = join(recordRoot(this.start), RECORD_DIR);
    } catch {
      this.directory = null;
    }
    this.write(startEntry(this.suite, this.run, this.startedAt));
  }

  end(fields: EndFields): void {
    if (!this.on || this.directory === null) return;
    let commit: string | null = null;
    try {
      commit = headCommit(this.start);
    } catch {
      commit = null;
    }
    this.write(
      endEntry(this.suite, this.run, this.startedAt, (this.now() - this.startedMs) / 1000, fields, commit),
    );
    this.directory = null; // one end per run
  }
}
