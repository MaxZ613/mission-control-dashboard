import { createHash } from "node:crypto";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { launchOptionsSchema, type Prepared, type PreparedSettings } from "@/api/agents";
import { HELLO_GATE_SUMMARIES } from "@/security/helloGate";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { LaunchSettings, LIMITS_HELLO_TEXT, REPOS_HELLO_TEXT, UNAPPROVED_TEXT } from "@/shell/LaunchSettings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  LAUNCH_ID,
  LAUNCH_REPO,
  launchesBody,
  launchItem,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "./AgentsPage";
import { launchChips, UNAPPROVED_LAUNCH_TEXT } from "./launch";
import { LaunchDialog } from "./LaunchDialog";
import { settingsMessage, SETTINGS_PURPOSE } from "./launchMessage";
import { startable } from "./PipelineDialog";
import { DIGEST_MISMATCH_TEXT, digestShown, GATE_DIGEST_TEXT } from "./SettingsHelloDialog";
import { summaryCallouts, summarySections } from "./summarySections";

/* B8a: the pipeline UI (chips, Next step, the launch dialog's options), the grouped summary, settings with Hello. */

const PIPE = "9f8e7d6c-0000-4000-8000-0000000000b1";
const REVIEW_ID = "1b2c3d4e-0000-4000-8000-0000000000a3";
const SNAP = "c".repeat(40);

/** A fix round's summary as the launcher builds it (every kind of line, the safety rules included). */
const SUMMARY = [
  "Template: Fix round (fix-round), version 0123456789ab",
  "Template source: refs/heads/v2-frontend @ 0123456789ab",
  "Changed since last launch: yes (was 89abcdef0123)",
  "Repository: Orion (id h:7a6b5c4d3e2f1a0b)",
  "Launch repos changed since last launch: no",
  `Base commit: ${SNAP}`,
  "Branch: mc/implementer-1b2c3d4e (the earlier launch's worktree)",
  "Model: opus",
  "Permission mode: acceptEdits",
  "Tool allowed: Read",
  "Tool allowed: Edit(**/*.py)",
  "Tool denied: Bash",
  "Always denied: edits under .claude/ (here, in your home folder and anywhere else), to any settings*.json and to .git (anywhere) or your git config",
  "Safety rule: Edit(//**/.claude/**)",
  "Safety rule: Write(//**/.claude/**)",
  "Safety rule: Edit(~/.gitconfig)",
  "Max turns: 120",
  "This run can't run commands (Bash, PowerShell, BashOutput and KillShell are denied)",
  "MCP servers: none (--strict-mcp-config)",
  "Params: brief_path=docs/briefs/b1.md, slot=4",
  "Resumes launch: 1b2c3d4e-0000-4000-8000-0000000000a1",
  `Pipeline: ${PIPE}; step: fix-round; fix round: 1`,
  `Follows launch: ${REVIEW_ID} (second-reviewer)`,
  "Reads a report written by an agent: review-report.md (copied from MissionControl/worktrees" +
    "/h-7a6b5c4d3e2f1a0b/mc" +
    "-1b2c3d4e/review-report.md)",
  "Review verdict (the reviewer agent's claim): changes; findings high 0, medium 2, low 1",
  "Reports: fix-result-5e6f7a8b.json (fixed and skipped counts, the agent's claim)",
  "Worktree: MissionControl/worktrees" + "/h-7a6b5c4d3e2f1a0b/mc-1b2c3d4e",
  "Session: continues 11111111-0000-4000-8000-000000000001 in a new session 22222222-0000-4000-8000-000000000002",
  "Parent launch: 1b2c3d4e-0000-4000-8000-0000000000a1",
  "Carried params: brief_path=docs/briefs/b1.md, slot=4",
  "Limits: 120 min wall clock; at most 3 launched runs at once",
  "Board hooks: on",
].join("\n");

const PREPARED: Prepared = {
  ok: true,
  launch_id: LAUNCH_ID,
  nonce: "d".repeat(32),
  summary: SUMMARY,
  summary_sha256: createHash("sha256").update(SUMMARY).digest("hex"),
  expires_in_s: 300,
  may_run_commands: false,
  presence: true,
};

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

function route(path: string, answer: (request: Request) => Response | Promise<Response>): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/launch/${path}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()));
      return answer(request);
    }),
  );
  return bodies;
}

beforeEach(() => {
  resetStores();
  mockApi();
});

afterEach(() => {
  setPresenceSigner(null);
});

describe("the grouped summary", () => {
  it("puts every line in exactly one labelled section, the safety rules counted in a disclosure", () => {
    const sections = summarySections(SUMMARY);
    expect(sections.map((s) => s.title)).toEqual([
      "What runs",
      "Where",
      "Model and mode",
      "Tools",
      "Limits",
      "Pipeline",
      "Params",
    ]);
    const counted = sections.reduce(
      (n, s) => n + s.rows.length + s.allowed.length + s.denied.length + s.safety.length,
      0,
    );
    expect(counted).toBe(SUMMARY.split("\n").length);
    const tools = sections.find((s) => s.id === "tools");
    expect(tools?.allowed).toEqual(["Read", "Edit(**/*.py)"]);
    expect(tools?.safety).toHaveLength(3);
    expect(summarySections("Something new: x")[0]?.title).toBe("Other"); // an unknown line is never dropped
  });

  it("calls out a changed template, a ref other than HEAD, commands and a report an agent wrote", () => {
    expect(summaryCallouts(SUMMARY, false).map((c) => c.id)).toEqual(["changed", "source", "agent-report"]);
    const plain =
      "Template source: HEAD @ 0123456789ab\nChanged since last launch: no\nThis run may run commands";
    expect(summaryCallouts(plain, false).map((c) => c.id)).toEqual(["commands"]);
    expect(summaryCallouts("Changed since last launch: first launch", true).map((c) => c.id)).toEqual([
      "commands",
    ]);
  });

  it("renders every summary field in the dialog once the disclosure is open", async () => {
    const user = userEvent.setup();
    render(
      <LaunchDialog
        title="Launch the fix round?"
        prepared={PREPARED}
        presence
        onClose={() => undefined}
        onStarted={() => undefined}
      />,
    );
    const dialog = await screen.findByRole("dialog", { name: "Launch the fix round?" });
    await user.click(within(dialog).getByRole("button", { name: /^Full summary/ })); // wi-i: starts collapsed
    const disclosure = within(dialog).getByText("Safety rules (3)");
    await user.click(disclosure);
    expect(disclosure.closest("details")).toHaveAttribute("open");
    for (const line of SUMMARY.split("\n")) {
      const at = line.indexOf(": ");
      const value = line.startsWith("Tool ") || line.startsWith("Safety rule: ") ? line.slice(at + 2) : line;
      const [key, rest] = at > 0 ? [line.slice(0, at), line.slice(at + 2)] : [null, line];
      if (line.startsWith("Tool ") || line.startsWith("Safety rule: "))
        expect(dialog).toHaveTextContent(value);
      else if (key === null) expect(dialog).toHaveTextContent(rest);
      else {
        expect(dialog).toHaveTextContent(key);
        expect(dialog).toHaveTextContent(rest);
      }
    }
    for (const title of ["What runs", "Where", "Model and mode", "Tools", "Limits", "Pipeline", "Params"])
      expect(within(dialog).getByRole("heading", { name: title })).toBeInTheDocument();
    expect(within(dialog).getByRole("list", { name: "Worth a second look" })).toHaveTextContent(
      "reads a report written by an agent",
    );
  });

  it("signs the hash of the summary as received, never of what the page shows", async () => {
    const committed = route("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    const signed: string[] = [];
    setPresenceSigner(
      signerWith((_purpose, message) => {
        signed.push(new TextDecoder().decode(message));
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    const user = userEvent.setup();
    renderApp(
      <LaunchDialog
        title="Launch the fix round?"
        prepared={PREPARED}
        presence
        onClose={() => undefined}
        onStarted={() => undefined}
      />,
    );
    const dialog = await screen.findByRole("dialog");
    // tamper with the rendered text: the signature must not follow it
    await user.click(within(dialog).getByRole("button", { name: /^Full summary/ })); // wi-i: starts collapsed
    const region = within(dialog).getByRole("region", { name: "Launch summary" });
    region.querySelectorAll("[data-summary-line]").forEach((node) => {
      node.textContent = "changed in the page";
    });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toHaveLength(1);
    });
    const hash = createHash("sha256").update(SUMMARY).digest("hex");
    expect(signed).toEqual([`${LAUNCH_ID}\0${"d".repeat(32)}\0${hash}`]);
  });
});

describe("pipeline chips and Next step", () => {
  const implementer = launchItem({
    launch_id: "1b2c3d4e-0000-4000-8000-0000000000a1",
    template_id: "implementer",
    status: "ended",
    end_reason: "completed",
    outcome: "success",
    pipeline_id: PIPE,
    step: "implementer",
    snapshot_commit: SNAP,
  });
  const review = launchItem({
    launch_id: REVIEW_ID,
    template_id: "second-reviewer",
    status: "ended",
    end_reason: "completed",
    outcome: "success",
    pipeline_id: PIPE,
    step: "second-reviewer",
    parent_launch: implementer.launch_id,
    verdict: "changes",
    findings: { high: 0, medium: 2, low: 1 },
    next: { template_id: "fix-round", parent_launch: REVIEW_ID },
  });
  const fix = launchItem({
    launch_id: "1b2c3d4e-0000-4000-8000-0000000000a4",
    template_id: "fix-round",
    pipeline_id: PIPE,
    step: "fix-round",
    fix_round: 1,
    fix_status: "reported",
    fixed: 2,
    skipped: 0,
  });

  it("gives every run of a pipeline the same pipeline chip, its step and round, and the agents' claims", () => {
    const pipeline = (item: typeof review) => launchChips(item).find((c) => c.id === "pipeline")?.text;
    expect(pipeline(implementer)).toBe("pipeline 9f8e7d6c");
    expect(pipeline(review)).toBe(pipeline(implementer));
    expect(pipeline(fix)).toBe(pipeline(implementer));
    expect(launchChips(review).map((c) => c.text)).toEqual(["pipeline 9f8e7d6c", "Review", "changes 0/2/1"]);
    expect(launchChips(fix).map((c) => c.text)).toEqual([
      "pipeline 9f8e7d6c",
      "Fix · round 1",
      "fixed 2 · skipped 0",
    ]);
    expect(launchChips({ ...review, verdict: "pass" }).find((c) => c.id === "verdict")?.tone).toBe("green");
    expect(
      launchChips({ ...review, verdict: "invalid", findings: null }).find((c) => c.id === "verdict"),
    ).toEqual(expect.objectContaining({ text: "invalid", tone: "red" }));
    expect(launchChips(launchItem())).toEqual([]); // a launch outside any pipeline has none
  });

  it("only a pipeline's first step (or a template outside one) starts a new launch", () => {
    const t = (id: string, step: string | null) => ({
      id,
      title: id,
      version: "a".repeat(64),
      models: ["opus"],
      params: [],
      step: step as never,
      may_run_commands: false,
      kind: "agent" as const,
    });
    expect(
      startable([
        t("smoke", null),
        t("implementer", "implementer"),
        t("second-reviewer", "second-reviewer"),
      ]).map((x) => x.id),
    ).toEqual(["smoke", "implementer"]);
  });

  it("Next step pre-fills the next template and its parent, carries the params, and launches nothing by itself", async () => {
    const options = route("options", (request) =>
      signedJson(request, {
        ok: true,
        templates: [
          {
            id: "fix-round",
            title: "Fix round",
            version: "a".repeat(64),
            models: ["opus", "sonnet"],
            params: ["brief_path"],
            step: "fix-round",
            may_run_commands: false,
          },
        ],
        briefs: ["docs/briefs/b1.md"],
        base_commit: SNAP,
        template_commit: SNAP,
        settings_approved: true,
      }),
    );
    const prepared = route("prepare", (request) => signedJson(request, PREPARED));
    const committed = route("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches: [review, implementer],
          settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }] },
        }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    const region = await screen.findByRole("region", { name: "Launched" });
    // s4-ui: an ended pipeline (no end time within 24 h) is folded to one row: its name, steps and last verdict
    const fold = within(region).getByRole("button", {
      name: /2 steps · last verdict changes \(agent's claim\)$/,
    });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    await user.click(fold);
    const rows = within(region).getAllByRole("row").slice(1);
    expect(within(rows[0] as HTMLElement).getByText("changes 0/2/1")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).queryByRole("button", { name: /^Next step/ })).toBeNull();
    expect(within(rows[0] as HTMLElement).queryByRole("button", { name: /^Resume/ })).toBeNull(); // a step continues by its next step
    await user.click(within(rows[0] as HTMLElement).getByRole("button", { name: /^Next step after/ }));
    const dialog = await screen.findByRole("dialog", { name: "Next step: Fix round" });
    await waitFor(() => {
      expect(within(dialog).getByLabelText("Template")).toHaveValue("fix-round");
    });
    expect(within(dialog).getByLabelText("Template")).toBeDisabled();
    expect(within(dialog).queryByLabelText("Brief")).toBeNull(); // carried, never asked again
    expect(options).toEqual([{ repo: LAUNCH_REPO, privacy: "off" }]);
    expect(prepared).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Review the launch" }));
    await waitFor(() => {
      expect(prepared).toEqual([
        {
          template_id: "fix-round",
          repo: LAUNCH_REPO,
          model: "opus",
          params: {},
          privacy: "off",
          parent_launch: REVIEW_ID,
        },
      ]);
    });
    const hello = await screen.findByRole("dialog", { name: "Launch the fix round?" });
    expect(committed).toEqual([]); // Hello first, always
    // wi-i R-I-4: through PipelineDialog, Hello signs the summary as prepare sent it, headline shown and collapsed
    const signed: string[] = [];
    setPresenceSigner(
      signerWith((_purpose, message) => {
        signed.push(new TextDecoder().decode(message));
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    expect(hello.querySelector("[data-summary-headline]")).not.toBeNull();
    expect(within(hello).getByRole("button", { name: /^Full summary/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    await user.click(within(hello).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toHaveLength(1);
    });
    expect(signed).toEqual([
      `${LAUNCH_ID}\0${"d".repeat(32)}\0${createHash("sha256").update(SUMMARY).digest("hex")}`,
    ]);
  });

  it("a new launch picks the template, the brief from the names and the slot", async () => {
    route("options", (request) =>
      signedJson(request, {
        ok: true,
        templates: [
          {
            id: "implementer",
            title: "Implementer",
            version: "a".repeat(64),
            models: ["opus", "sonnet"],
            params: ["brief_path", "slot"],
            step: "implementer",
            may_run_commands: false,
          },
          {
            id: "second-reviewer",
            title: "Second reviewer",
            version: "b".repeat(64),
            models: ["opus"],
            params: ["brief_path"],
            step: "second-reviewer",
            may_run_commands: false,
          },
        ],
        briefs: ["docs/briefs/a.md", "docs/briefs/b1.md"],
        base_commit: SNAP,
        template_commit: SNAP,
        settings_approved: true,
      }),
    );
    const prepared = route("prepare", (request) => signedJson(request, PREPARED));
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }] },
        }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    const region = await screen.findByRole("region", { name: "Launched" });
    await user.click(within(region).getByRole("button", { name: "New launch" }));
    const dialog = await screen.findByRole("dialog", { name: "New launch" });
    const template = await within(dialog).findByLabelText("Template");
    await waitFor(() => {
      expect(template).toHaveValue("implementer");
    });
    expect(within(template).queryByText("Second reviewer")).toBeNull();
    await user.selectOptions(within(dialog).getByLabelText("Brief"), "docs/briefs/b1.md");
    await user.clear(within(dialog).getByLabelText(/slot/));
    await user.type(within(dialog).getByLabelText(/slot/), "12");
    expect(within(dialog).getByRole("button", { name: "Review the launch" })).toBeDisabled();
    await user.clear(within(dialog).getByLabelText(/slot/));
    await user.type(within(dialog).getByLabelText(/slot/), "4");
    await user.selectOptions(within(dialog).getByLabelText("Model"), "sonnet");
    await user.click(within(dialog).getByRole("button", { name: "Review the launch" }));
    await waitFor(() => {
      expect(prepared).toEqual([
        {
          template_id: "implementer",
          repo: LAUNCH_REPO,
          model: "sonnet",
          params: { brief_path: "docs/briefs/b1.md", slot: 4 },
          privacy: "off",
        },
      ]);
    });
  });

  it("says when the settings are unapproved", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          settings_approved: false,
          settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }] },
        }),
      }),
    );
    renderApp(<AgentsPage />);
    const region = await screen.findByRole("region", { name: "Launched" });
    expect(await within(region).findByText(UNAPPROVED_LAUNCH_TEXT)).toBeInTheDocument();
  });
});

describe("settings changes with Windows Hello", () => {
  const withRepo = (over = {}) =>
    launchesBody({
      settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }] },
      ...over,
    });
  const PREPARED_SETTINGS: PreparedSettings = {
    ok: true,
    change_id: "5c6d7e8f-0000-4000-8000-0000000000c1",
    nonce: "e".repeat(32),
    summary: [
      "Launch settings change (needs Windows Hello)",
      "Change: template ref -> v2-frontend",
      "Template ref: HEAD -> refs/heads/v2-frontend",
      "Limits: runs at once 3 -> 3; minutes per run 120 -> 120; cost alert $30.00/h -> $30.00/h",
      "After the change: template ref refs/heads/v2-frontend; 1 launch repos",
      "  Repo: Orion (id h:7a6b5c4d3e2f1a0b)",
      `Settings digest: ${"f".repeat(64)}`,
    ].join("\n"),
    doc_sha256: "f".repeat(64),
    expires_in_s: 300,
    presence: true,
  };

  it("a change that needs Hello is prepared, shown, signed over its digest and committed", async () => {
    const direct = route("settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    const prepare = route("settings/prepare", (request) => signedJson(request, PREPARED_SETTINGS));
    const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
    const signed: { purpose: string; message: string }[] = [];
    setPresenceSigner(
      signerWith((purpose, message) => {
        signed.push({ purpose, message: new TextDecoder().decode(message) });
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    server.use(...agentsHandlers({ launches: withRepo() }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const card = await screen.findByRole("region", { name: "Launch" });
    await user.type(await within(card).findByLabelText(/git ref/), "v2-frontend");
    await user.click(within(card).getByRole("button", { name: "Save ref" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
    expect(direct).toEqual([{ template_ref: "v2-frontend" }]);
    expect(prepare).toEqual([{ change: { template_ref: "v2-frontend" }, privacy: "off" }]);
    expect(dialog).toHaveTextContent("refs/heads/v2-frontend");
    expect(dialog).toHaveTextContent("f".repeat(64));
    expect(commit).toEqual([]); // nothing saved before Hello
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(commit).toEqual([
        { change_id: PREPARED_SETTINGS.change_id, nonce: "e".repeat(32), signature: "c2lnbmF0dXJl" },
      ]);
    });
    expect(signed).toEqual([
      {
        purpose: "mc-settings-v1",
        message: `${PREPARED_SETTINGS.change_id}\0${"e".repeat(32)}\0${"f".repeat(64)}`,
      },
    ]);
    expect(SETTINGS_PURPOSE).toBe("mc-settings-v1");
    expect(new TextDecoder().decode(settingsMessage("a", "b", "c"))).toBe("a\0b\0c");
    expect(await within(card).findByText(/Saved with Windows Hello/)).toBeInTheDocument();
  });

  it("a Hello refusal saves nothing", async () => {
    route("settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    route("settings/prepare", (request) => signedJson(request, PREPARED_SETTINGS));
    const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
    setPresenceSigner(signerWith(() => Promise.reject(new PresenceError("cancelled"))));
    server.use(...agentsHandlers({ launches: withRepo() }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const card = await screen.findByRole("region", { name: "Launch" });
    await user.type(await within(card).findByLabelText(/git ref/), "v2-frontend");
    await user.click(within(card).getByRole("button", { name: "Save ref" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Nothing was saved.");
    expect(commit).toEqual([]);
  });

  it("a summary whose last line is not the signed digest cannot be approved (review M4)", async () => {
    route("settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    const other = { ...PREPARED_SETTINGS, doc_sha256: "a".repeat(64) };
    route("settings/prepare", (request) => signedJson(request, other));
    const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
    const signed: string[] = [];
    setPresenceSigner(
      signerWith((purpose) => {
        signed.push(purpose);
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    server.use(...agentsHandlers({ launches: withRepo() }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const card = await screen.findByRole("region", { name: "Launch" });
    await user.type(await within(card).findByLabelText(/git ref/), "v2-frontend");
    await user.click(within(card).getByRole("button", { name: "Save ref" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
    expect(within(dialog).getByRole("alert")).toHaveTextContent(DIGEST_MISMATCH_TEXT);
    expect(within(dialog).getByRole("button", { name: "Approve with Windows Hello" })).toBeDisabled();
    expect(signed).toEqual([]);
    expect(commit).toEqual([]);
    expect(digestShown(PREPARED_SETTINGS)).toBe(true);
    expect(digestShown({ ...PREPARED_SETTINGS, summary: `${PREPARED_SETTINGS.summary}\nextra` })).toBe(false);
  });

  it("a settings prepare whose digest is a Hello gate sentence's is never signed (5.2 AS review)", async () => {
    route("settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    // a forged prepare: the digest of the wipe's approval, shown as the summary's last line (so M4's check passes)
    const wipeDigest = createHash("sha256").update(HELLO_GATE_SUMMARIES.wipe, "utf8").digest("hex");
    const lines = PREPARED_SETTINGS.summary.split("\n");
    const forged = {
      ...PREPARED_SETTINGS,
      doc_sha256: wipeDigest,
      summary: [...lines.slice(0, -1), `Settings digest: ${wipeDigest}`].join("\n"),
    };
    route("settings/prepare", (request) => signedJson(request, forged));
    const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
    const signed: string[] = [];
    setPresenceSigner(
      signerWith((purpose) => {
        signed.push(purpose);
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    server.use(...agentsHandlers({ launches: withRepo() }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const card = await screen.findByRole("region", { name: "Launch" });
    await user.type(await within(card).findByLabelText(/git ref/), "v2-frontend");
    await user.click(within(card).getByRole("button", { name: "Save ref" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(GATE_DIGEST_TEXT);
    expect(signed).toEqual([]);
    expect(commit).toEqual([]);
  });

  it("a repo not in the last approved settings and changed launch repos are called out", () => {
    const lines = [
      "Launch repos changed since last launch: yes",
      "Not approved before: Orion (id h:7a6b5c4d3e2f1a0b) at C:\\work\\orion",
    ].join("\n");
    expect(summaryCallouts(lines, false).map((c) => c.id)).toEqual(["repos-changed", "unapproved-repo"]);
    expect(summaryCallouts("Launch repos changed since last launch: no", false)).toEqual([]);
    // stage 4 A1 review R1: a limit raised by hand above the approval is called out and sits in the change section
    const raised = "Limits last approved: runs at once 3; minutes per run 120; cost alert $30.00/h";
    expect(summaryCallouts(raised, false).map((c) => c.id)).toEqual(["unapproved-limits"]);
    expect(summarySections(raised)[0]?.id).toBe("change");
    const change = summarySections(lines).find((s) => s.rows.some((r) => r.key === "Not approved before"));
    expect(change?.title).toBeDefined();
  });

  it("one malformed template or brief in the options is dropped, not the whole list (review L7)", () => {
    const good = {
      id: "implementer",
      title: "Implementer",
      version: "a".repeat(64),
      models: ["opus"],
      params: ["brief_path", "slot"],
      step: "implementer",
      may_run_commands: true,
    };
    const parsed = launchOptionsSchema.parse({
      ok: true,
      templates: [good, { ...good, id: "Bad Id" }],
      briefs: ["b1.md", 7],
      base_commit: null,
      template_commit: null,
      settings_approved: true,
    });
    expect(parsed.templates.map((t) => t.id)).toEqual(["implementer"]);
    expect(parsed.briefs).toEqual(["b1.md"]);
  });

  it("unapproved settings show a banner whose button approves the current state with Hello", async () => {
    route("settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    const prepare = route("settings/prepare", (request) => signedJson(request, PREPARED_SETTINGS));
    server.use(...agentsHandlers({ launches: withRepo({ settings_approved: false }) }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const card = await screen.findByRole("region", { name: "Launch" });
    expect(await within(card).findByText(UNAPPROVED_TEXT)).toBeInTheDocument();
    await user.click(within(card).getByRole("button", { name: "Review and approve" }));
    await screen.findByRole("dialog", { name: "Approve this settings change?" });
    expect(prepare).toEqual([{ change: { approve: "current" }, privacy: "off" }]);
  });

  describe("stage 4 A1: removing a repo and tightening a limit need Hello too", () => {
    const helloRequired = () =>
      route("settings", (request) =>
        signedJson(
          request,
          { detail: { error: "hello required", message: "This change needs Windows Hello." } },
          403,
        ),
      );
    const prepared = (lines: string[]): PreparedSettings => ({
      ...PREPARED_SETTINGS,
      summary: [
        "Launch settings change (needs Windows Hello)",
        ...lines,
        `Settings digest: ${"f".repeat(64)}`,
      ].join("\n"),
    });
    const REMOVAL = prepared([
      "Change: remove a launch repo",
      "Repo removed: Orion (id h:7a6b5c4d3e2f1a0b) at C:\\work\\orion",
      "Limits: runs at once 3 -> 3; minutes per run 120 -> 120; cost alert $30.00/h -> $30.00/h",
      "After the change: template ref HEAD; 0 launch repos",
    ]);
    const TIGHTER = prepared([
      "Change: change the limits",
      "Limits: runs at once 3 -> 2; minutes per run 120 -> 120; cost alert $30.00/h -> $30.00/h",
      "After the change: template ref HEAD; 1 launch repos",
    ]);
    const okSigner = () => {
      const signed: string[] = [];
      setPresenceSigner(
        signerWith((purpose) => {
          signed.push(purpose);
          return Promise.resolve("c2lnbmF0dXJl");
        }),
      );
      return signed;
    };

    it("the notes say a removal and a tighter limit need Windows Hello", async () => {
      server.use(...agentsHandlers({ launches: withRepo() }));
      renderApp(<LaunchSettings />);
      const card = await screen.findByRole("region", { name: "Launch" });
      expect(await within(card).findByText(new RegExp(LIMITS_HELLO_TEXT))).toBeInTheDocument();
      expect(within(card).getByText(new RegExp(REPOS_HELLO_TEXT))).toBeInTheDocument();
      expect(within(card).queryByText(/no Hello|not locked/i)).toBeNull(); // (requests are off: no requests note)
    });

    it("removing a repo goes through the Hello dialog, which names the repo, and saves only on approval", async () => {
      const direct = helloRequired();
      const prepare = route("settings/prepare", (request) => signedJson(request, REMOVAL));
      const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
      const signed = okSigner();
      server.use(...agentsHandlers({ launches: withRepo() }));
      const user = userEvent.setup();
      renderApp(<LaunchSettings />);
      const card = await screen.findByRole("region", { name: "Launch" });
      await user.click(await within(card).findByRole("button", { name: "Remove Orion" }));
      await user.click(within(card).getByRole("button", { name: "Confirm remove" }));
      const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
      expect(direct).toEqual([{ repo_remove: { id: LAUNCH_REPO } }]);
      expect(prepare).toEqual([{ change: { repo_remove: { id: LAUNCH_REPO } }, privacy: "off" }]);
      expect(dialog).toHaveTextContent("Repo removedOrion (id h:7a6b5c4d3e2f1a0b)"); // a key and its value
      expect(commit).toEqual([]);
      await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
      await waitFor(() => {
        expect(commit).toHaveLength(1);
      });
      expect(signed).toEqual(["mc-settings-v1"]);
      expect(
        await within(card).findByText("Removed from the launch repos. Saved with Windows Hello."),
      ).toBeInTheDocument();
    });

    it("a cancelled removal sends no commit and says it was not saved", async () => {
      helloRequired();
      route("settings/prepare", (request) => signedJson(request, REMOVAL));
      const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
      const signed = okSigner();
      server.use(...agentsHandlers({ launches: withRepo() }));
      const user = userEvent.setup();
      renderApp(<LaunchSettings />);
      const card = await screen.findByRole("region", { name: "Launch" });
      await user.click(await within(card).findByRole("button", { name: "Remove Orion" }));
      await user.click(within(card).getByRole("button", { name: "Confirm remove" }));
      const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
      await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).toBeNull();
      });
      expect(await within(card).findByText("Not saved.")).toBeInTheDocument();
      expect(commit).toEqual([]);
      expect(signed).toEqual([]);
      expect(within(card).getByText("C:\\work\\orion")).toBeInTheDocument(); // still listed
    });

    it("saving a tighter limit goes through the Hello dialog and saves only on approval", async () => {
      const direct = helloRequired();
      const prepare = route("settings/prepare", (request) => signedJson(request, TIGHTER));
      const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
      okSigner();
      server.use(...agentsHandlers({ launches: withRepo() }));
      const user = userEvent.setup();
      renderApp(<LaunchSettings />);
      const card = await screen.findByRole("region", { name: "Launch" });
      const runs = await within(card).findByLabelText(/Runs at once/);
      const save = within(card).getByRole("button", { name: "Save limits" });
      expect(save).toBeDisabled(); // the stored values: nothing to approve
      await user.clear(runs);
      await user.type(runs, "2");
      await user.click(save);
      const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
      const limits = { limits: { max_runs: 2, wall_s: 7200, cost_per_hour: 30 } };
      expect(direct).toEqual([limits]);
      expect(prepare).toEqual([{ change: limits, privacy: "off" }]);
      expect(dialog).toHaveTextContent("runs at once 3 -> 2");
      await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
      await waitFor(() => {
        expect(commit).toHaveLength(1);
      });
      expect(await within(card).findByText("Limits saved. Saved with Windows Hello.")).toBeInTheDocument();
    });

    it("a tighter limit that Windows Hello refuses saves nothing", async () => {
      helloRequired();
      route("settings/prepare", (request) => signedJson(request, TIGHTER));
      const commit = route("settings/commit", (request) => signedJson(request, { ok: true }));
      setPresenceSigner(signerWith(() => Promise.reject(new PresenceError("cancelled"))));
      server.use(...agentsHandlers({ launches: withRepo() }));
      const user = userEvent.setup();
      renderApp(<LaunchSettings />);
      const card = await screen.findByRole("region", { name: "Launch" });
      const runs = await within(card).findByLabelText(/Runs at once/);
      await user.clear(runs);
      await user.type(runs, "2");
      await user.click(within(card).getByRole("button", { name: "Save limits" }));
      const dialog = await screen.findByRole("dialog", { name: "Approve this settings change?" });
      await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent("Nothing was saved.");
      expect(commit).toEqual([]);
    });

    it("a removed repo's summary line sits in the change section", () => {
      const change = summarySections(REMOVAL.summary).find((s) => s.id === "change");
      expect(change?.rows.map((r) => r.key)).toContain("Repo removed");
      expect(summarySections(REMOVAL.summary).some((s) => s.id === "other")).toBe(false);
    });
  });
});
