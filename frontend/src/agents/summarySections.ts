/*
 * B8a: the launch summary (and a settings change's summary) laid out in labelled sections for reading. The summary text
 * the collector built is what Windows Hello signs (its sha256, from the string as received, never from the DOM): this
 * only groups its lines. Every line lands in exactly one section, an unknown line in "Other", so nothing is hidden; the
 * launcher's always-denied rules sit in a disclosure that shows its count and opens.
 */

export type SectionId =
  | "request"
  | "runs"
  | "where"
  | "mode"
  | "tools"
  | "limits"
  | "pipeline"
  | "params"
  | "change"
  | "after"
  | "other";

export const SECTION_TITLES: Record<SectionId, string> = {
  request: "Requested by an agent", // B8c
  runs: "What runs",
  where: "Where",
  mode: "Model and mode",
  tools: "Tools",
  limits: "Limits",
  pipeline: "Pipeline",
  params: "Params",
  change: "The change",
  after: "After the change",
  other: "Other",
};

const ORDER: SectionId[] = [
  "request", // B8c: first, so the claim is read before the rest
  "change",
  "runs",
  "where",
  "mode",
  "tools",
  "limits",
  "pipeline",
  "params",
  "after",
  "other",
];

/** One summary line: a key and value (split at the first ": "), or a plain line (key null). `line` is the exact text. */
export interface SummaryRow {
  line: string;
  key: string | null;
  value: string;
  mono: boolean;
}

export interface SummarySection {
  id: SectionId;
  title: string;
  rows: SummaryRow[];
  allowed: string[];
  denied: string[];
  /** the launcher's own deny rules ("Safety rule: ..."), shown in a disclosure with its count */
  safety: string[];
}

export interface Callout {
  id:
    | "changed"
    | "commands"
    | "source"
    | "agent-report"
    | "repos-changed"
    | "unapproved-repo"
    | "unapproved-limits" // stage 4 A1 review R1
    | "agent-request"; // B8c
  text: string;
}

const PREFIXES: [string, SectionId][] = [
  // B8c (Draft 2 H10): a launch request's section (it leads the summary; an agent may have written the brief)
  ["Requested by an agent: ", "request"],
  ["Request: ", "request"],
  ["Claimed session: ", "request"],
  ["Brief blob: ", "request"],
  ["Brief (first lines):", "request"],
  ["  | ", "request"],
  ["Launch requests: ", "change"],
  ["Launch settings change", "change"],
  ["Change: ", "change"],
  ["Template ref: ", "change"],
  ["Repo added: ", "change"],
  ["Repo renamed: ", "change"],
  ["Repo removed: ", "change"], // stage 4 A1: a removal is a Hello change too
  ["Template ref last approved: ", "change"],
  ["Not approved before: ", "change"],
  ["Limits last approved: ", "change"], // stage 4 A1 review R1: a limit raised by hand above the approval
  ["After the change: ", "after"],
  ["  Repo: ", "after"],
  ["Settings digest: ", "after"],
  ["Template: ", "runs"],
  // wi-i2: a saved job's (or the restart's) title line and the About sentence right after it read with the template's
  ["Job: ", "runs"],
  ["About: ", "runs"],
  ["Template source: ", "runs"],
  ["Changed since last launch: ", "runs"],
  ["Prompt (first lines):", "runs"],
  ["  > ", "runs"],
  ["Repository: ", "where"],
  ["Repository path: ", "where"],
  ["Launch repos changed since last launch: ", "where"],
  ["Base commit: ", "where"],
  ["Branch: ", "where"],
  ["Worktree: ", "where"],
  ["Model: ", "mode"],
  ["Permission mode: ", "mode"],
  ["Max turns: ", "mode"],
  ["This run ", "mode"],
  ["MCP servers: ", "mode"],
  ["Board hooks: ", "mode"],
  ["Tool allowed: ", "tools"],
  ["Tools allowed: ", "tools"],
  ["Tool denied: ", "tools"],
  ["Always denied: ", "tools"],
  ["Safety rule: ", "tools"],
  ["Limits: ", "limits"],
  ["Pipeline: ", "pipeline"],
  ["Follows launch: ", "pipeline"],
  ["Reviews: ", "pipeline"],
  ["Writes only: ", "pipeline"],
  ["Reads a report written by an agent: ", "pipeline"],
  ["Review verdict ", "pipeline"],
  ["Reports: ", "pipeline"],
  ["Session: ", "pipeline"],
  ["Parent launch: ", "pipeline"],
  ["Carried params: ", "pipeline"],
  ["Resumes launch: ", "pipeline"],
  ["Params: ", "params"],
];

const MONO_KEYS = new Set([
  "Template source",
  "Base commit",
  "Branch",
  "Worktree",
  "Repository path",
  "Reviews",
  "Settings digest",
  "Pipeline",
  "Follows launch",
  "Parent launch",
  "Session",
  "Resumes launch",
  "Reports",
  "Request", // B8c
  "Claimed session",
  "Brief blob",
]);

function sectionOf(line: string): SectionId {
  for (const [prefix, id] of PREFIXES) if (line.startsWith(prefix)) return id;
  return "other";
}

function rowOf(line: string): SummaryRow {
  const at = line.indexOf(": ");
  // C9 U-14: a loop launch's plain sentence ("It runs no agent-written code: ...") is a sentence, not a label and value
  if (
    at <= 0 ||
    line.startsWith("  > ") ||
    line.startsWith("  | ") ||
    line.startsWith("It runs no agent-written code: ")
  )
    return { line, key: null, value: line, mono: false };
  const key = line.slice(0, at).trim();
  const value = line.slice(at + 2);
  return { line, key, value, mono: MONO_KEYS.has(key) || /\b[0-9a-f]{12,}\b/.test(value) };
}

export function summarySections(summary: string): SummarySection[] {
  const sections = new Map<SectionId, SummarySection>();
  for (const line of summary.split("\n")) {
    if (line === "") continue;
    const id = sectionOf(line);
    let section = sections.get(id);
    if (section === undefined) {
      section = { id, title: SECTION_TITLES[id], rows: [], allowed: [], denied: [], safety: [] };
      sections.set(id, section);
    }
    if (line.startsWith("Tool allowed: ")) section.allowed.push(line.slice("Tool allowed: ".length));
    else if (line.startsWith("Tool denied: ")) section.denied.push(line.slice("Tool denied: ".length));
    else if (line.startsWith("Safety rule: ")) section.safety.push(line.slice("Safety rule: ".length));
    else section.rows.push(rowOf(line));
  }
  return ORDER.flatMap((id) => {
    const section = sections.get(id);
    return section === undefined ? [] : [section];
  });
}

export const AGENT_REQUEST_TEXT = "The brief may have been written by an agent: open it before approving.";

/** What the dialog highlights above the sections (each from a summary line, so it says nothing the summary doesn't). */
export function summaryCallouts(summary: string, mayRunCommands: boolean): Callout[] {
  const lines = summary.split("\n");
  const value = (prefix: string) => lines.find((l) => l.startsWith(prefix))?.slice(prefix.length) ?? null;
  const out: Callout[] = [];
  // B8c (Draft 2 H1): first, so it is read before Hello is asked
  if (lines.some((l) => l.startsWith("Requested by an agent: ")))
    out.push({ id: "agent-request", text: AGENT_REQUEST_TEXT });
  const changed = value("Changed since last launch: ");
  if (changed !== null && changed.startsWith("yes"))
    out.push({ id: "changed", text: `The template changed since its last launch (${changed}).` });
  const repos = value("Launch repos changed since last launch: ");
  if (repos !== null && repos.startsWith("yes"))
    out.push({ id: "repos-changed", text: "The launch repos changed since the last launch." });
  if (lines.some((l) => l.startsWith("Not approved before: ")))
    out.push({ id: "unapproved-repo", text: "A launch repo here was not in the last approved settings." });
  if (lines.some((l) => l.startsWith("Limits last approved: ")))
    out.push({ id: "unapproved-limits", text: "A limit here is looser than the last approved settings." });
  if (mayRunCommands || lines.includes("This run may run commands"))
    // C9 U-17: the chip's full words are a plain answer under its short label, not the label said twice
    out.push({ id: "commands", text: "May run commands: yes" });
  const source = value("Template source: ");
  if (source !== null && !source.startsWith("HEAD "))
    out.push({
      id: "source",
      text: `The template comes from ${source.split(" @ ")[0] ?? source}, not HEAD.`,
    });
  if (lines.some((l) => l.startsWith("Reads a report written by an agent: ")))
    out.push({
      id: "agent-report",
      text: "This run reads a report written by an agent (the reviewer's findings are its own claim).",
    });
  return out;
}

/*
 * wi-i: the headline at the top of the summary, for reading it in a glance: what runs, where, which model (or profile),
 * and a chip for every callout. Built only from the rows `summarySections` parses and the callouts `summaryCallouts`
 * finds, so it says nothing the summary doesn't: a field whose line is missing (or appears more than once, so the
 * headline can't tell which one is meant) is left out. Display only: Hello signs the summary string, never this.
 */

export type HeadlineFieldId = "about" | "decision" | "what" | "brief" | "where" | "model";

export interface HeadlineField {
  id: HeadlineFieldId;
  label: string;
  text: string;
}

export type HeadlineChipId = Callout["id"] | "real-profile" | "grader-changed";

/** A chip: `short` is what it shows, `text` its full words (its accessible name). */
export interface HeadlineChip {
  id: HeadlineChipId;
  short: string;
  text: string;
}

export interface SummaryHeadline {
  fields: HeadlineField[];
  /** every callout, in summaryCallouts' order (the agent-request one first), then the real-profile and grader ones */
  chips: HeadlineChip[];
}

const CHIP_SHORT: Record<HeadlineChipId, string> = {
  "agent-request": AGENT_REQUEST_TEXT, // never shortened: it leads, in full
  changed: "Template changed",
  "repos-changed": "Launch repos changed",
  "unapproved-repo": "Repo not approved before",
  "unapproved-limits": "Looser limit",
  commands: "May run commands",
  source: "Not from HEAD",
  "agent-report": "Reads an agent's report",
  "real-profile": "Real profile",
  "grader-changed": "Grader changed",
};

/** The real-profile chip's full words (the job dialog's own note says it in its words too). */
export const REAL_PROFILE_CHIP_TEXT = "This run uses your real profile: it can read the app secret.";

/**
 * wi-i second review R-I-1/R-I-2: the full sections start collapsed by kind, never by length. Only a task launch, a
 * saved job or the restart (a `Template:` or `Job:` title line at column 0) collapses, and never an agent's launch
 * request (its params, commands and parent launch are the agent's choices too). A loop launch or decision (a `Loop:` or
 * `Grader pin:` line), a settings change and anything else show every line, open: there, the lines are what Hello signs.
 */
export function startsCollapsed(summary: string, headline: SummaryHeadline | null): boolean {
  if (headline === null) return false;
  const lines = summary.split("\n");
  const at0 = (prefix: string) => lines.some((l) => l.startsWith(prefix));
  return (
    (at0("Template: ") || at0("Job: ")) &&
    !at0("Requested by an agent: ") &&
    !at0("Loop: ") &&
    !at0("Grader pin: ")
  );
}

/** A task launch's brief, from its `Params: brief_path=...` value (key=value pairs joined by ", "). */
function briefOf(params: string): string | null {
  const pair = params.split(", ").find((p) => p.startsWith("brief_path="));
  return pair === undefined ? null : pair.slice("brief_path=".length);
}

/** "Title (id), version abc" -> its title. */
function titleOf(head: string): string {
  return /^(.+) \([^()]*\)(?:,? version [0-9a-f]+)?$/.exec(head)?.[1] ?? head;
}

/** "Name (id h:...), the dashboard's own launch repo" -> "Name"; "id h:..." (a privacy level's) stays as it is. */
function repoOf(value: string): string {
  const at = value.indexOf(" (id ");
  return at > 0 ? value.slice(0, at) : value;
}

const present = (part: string | null): part is string => part !== null && part !== "";

export function summaryHeadline(summary: string, mayRunCommands: boolean): SummaryHeadline | null {
  const lines = summary.split("\n");
  const rows = summarySections(summary).flatMap((s) => s.rows);
  /**
   * the value of the one row with one of these keys; null when there is none, or more than one. Second review R-I-3:
   * only a line that starts with its key at column 0, so an indented line (a grader file's path "  Decision: x", a
   * brief or prompt preview) never feeds the headline.
   */
  const only = (...keys: string[]): string | null => {
    const found = rows.filter(
      (r) => r.key !== null && keys.includes(r.key) && r.line.startsWith(`${r.key}: `),
    );
    return found.length === 1 ? (found[0]?.value ?? null) : null;
  };
  const fields: HeadlineField[] = [];
  // wi-i2: a saved job's, the restart's or the stage-end script's one plain sentence (the collector's `About:` line, in
  // the signed summary right after the title line) leads, as "What it does"; none, or two, leave it out
  const about = only("About");
  if (about !== null && present(about)) fields.push({ id: "about", label: "What it does", text: about });
  // review R1: a loop decision runs nothing: its headline is the decision, not "What runs"
  const decision = only("Decision");
  if (decision !== null && present(decision))
    fields.push({ id: "decision", label: "Decision", text: decision });

  // review R6: only a template's or job's title line has a "; a saved job, no model" tail (their titles hold no ";");
  // a loop's goal is free text and is shown whole
  const titled = decision === null ? only("Template", "Job") : null;
  const loop = decision === null && titled === null ? only("Loop") : null;
  let tail: string | null = null;
  if (titled !== null) {
    const at = titled.lastIndexOf("; ");
    const head = at < 0 ? titled : titled.slice(0, at);
    tail = at < 0 ? null : titled.slice(at + 2);
    const title = titleOf(head);
    if (present(title)) fields.push({ id: "what", label: "What runs", text: title });
  } else if (loop !== null && present(loop))
    fields.push({ id: "what", label: "What runs", text: titleOf(loop) });

  // second review R-I-5: the brief a task launch follows, from its Params line's brief_path (left out when absent)
  const params = only("Params");
  const brief = params === null ? null : briefOf(params);
  if (brief !== null && present(brief)) fields.push({ id: "brief", label: "Brief", text: brief });

  const repo = only("Repository");
  const place = only("Branch") ?? only("Worktree");
  const where = [repo === null ? null : repoOf(repo), place].filter(present);
  if (where.length > 0) fields.push({ id: "where", label: "Where", text: where.join(" · ") });

  const model = only("Model", "Models");
  const mode = model === null ? null : only("Permission mode");
  const environment = only("Environment");
  const profile =
    environment === null
      ? null
      : environment.startsWith("real.")
        ? "real profile"
        : environment.startsWith("sandbox,")
          ? "sandbox profile"
          : null;
  // review R8: "a saved job, no model" reads as "No model (a saved job)"
  const noModel = tail === null ? null : /^(.+), no model$/.exec(tail);
  const tailText = noModel?.[1] === undefined ? tail : `No model (${noModel[1]})`;
  const modelText = model === null ? tailText : mode === null ? model : `${model} · ${mode} mode`;
  const modelParts = [modelText, profile].filter(present);
  if (modelParts.length > 0)
    fields.push({
      id: "model",
      label: profile === null ? "Model" : "Model and profile",
      text: modelParts.join(" · "),
    });

  const chips: HeadlineChip[] = summaryCallouts(summary, mayRunCommands).map((c) => ({
    id: c.id,
    short: CHIP_SHORT[c.id],
    text: c.text,
  }));
  // review R4: a risk chip comes from its line, like the callouts, whatever the fields' uniqueness rule says
  if (lines.some((l) => l.startsWith("Environment: real.")))
    chips.push({ id: "real-profile", short: CHIP_SHORT["real-profile"], text: REAL_PROFILE_CHIP_TEXT });
  // review R3: a loop's changed grader (its own line; the main risk of a loop)
  const grader = lines.find((l) => l.startsWith("Grader changed since the last approved pin: "));
  if (grader !== undefined)
    chips.push({ id: "grader-changed", short: CHIP_SHORT["grader-changed"], text: `${grader}.` });
  return fields.length === 0 && chips.length === 0 ? null : { fields, chips };
}
