import { createHash } from "node:crypto";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Prepared } from "@/api/agents";
import type { Job } from "@/agents/jobs";
import { jobBlurb, RESTART_BLURB, RESTART_TITLE } from "@/agents/jobs/model";
import { HELLO_REFUSED_TEXT } from "@/agents/LaunchDialog";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { mockApi } from "@/shell/test-utils";
import { AGENTS_BASE, agentsHandlers, LAUNCH_ID, LAUNCH_REPO, launchesBody, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import def from "./index";
import { jobIconKind } from "./icons";
import {
  EMPTY_HINT,
  EMPTY_TEXT,
  GONE_LABEL,
  GONE_TEXT,
  NO_REPO_TEXT,
  READING_TEXT,
  WAITING_LABEL,
} from "./QuickLaunch";
import {
  jobOptions,
  MAX_BUTTONS,
  NONE_LABEL,
  pickedJobs,
  quickLaunchSettingsSchema,
  resetOfferedJobs,
  setOfferedJobs,
} from "./settings";
import { renderCard } from "./testCard";

/* C8: the quick launch pad: its states, its settings, and that every start goes through the job form and Windows Hello. */

const TEMPLATE_COMMIT = "0123456789abcdef0123" + "456789abcdef01234567";
const C1 = "c1".repeat(20);

const SOAK: Job = {
  id: "soak",
  title: "Real-agent soak",
  version: "5".repeat(64),
  env: "real",
  where: "export",
  params: [
    { name: "minutes", type: "int", min: 1, max: 110, default: 60 },
    { name: "api", type: "app_port" },
  ],
};
const FULL: Job = {
  id: "full-tests",
  title: "Full test run",
  version: "f".repeat(64),
  env: "sandbox",
  where: "worktree",
  params: [{ name: "commit", type: "commit", choices: [C1] }],
};

const SUMMARY = "Job: Full test run (full-tests); a saved job, no model\nEnvironment: sandbox";
const PREPARED: Prepared = {
  ok: true,
  launch_id: LAUNCH_ID,
  nonce: "d".repeat(32),
  summary: SUMMARY,
  summary_sha256: createHash("sha256").update(SUMMARY).digest("hex"),
  expires_in_s: 300,
  may_run_commands: true,
  presence: true,
};

const health = { state: "ok" as const, data: { collector: "running" } };

/** POST /api/agents/launch/<action>, recording each body. */
function route(action: "options" | "prepare" | "commit", answer: (request: Request) => Promise<Response>) {
  const bodies: Record<string, unknown>[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/launch/${action}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()) as Record<string, unknown>);
      return answer(request);
    }),
  );
  return bodies;
}

function withJobs(jobs: Job[] = [SOAK, FULL]) {
  server.use(
    ...agentsHandlers({
      launches: launchesBody({
        settings: { repos: [{ id: LAUNCH_REPO, name: "Mission Control", path: null }] },
      }),
    }),
  );
  return route("options", (request) =>
    signedJson(request, {
      ok: true,
      templates: [],
      briefs: null,
      base_commit: TEMPLATE_COMMIT,
      template_commit: TEMPLATE_COMMIT,
      settings_approved: true,
      jobs,
    }),
  );
}

function signer(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

const picks = (...ids: string[]) =>
  Object.fromEntries(Array.from({ length: MAX_BUTTONS }, (_, i) => [`job${String(i + 1)}`, ids[i] ?? ""]));

beforeEach(() => {
  mockApi();
  resetOfferedJobs();
});

afterEach(() => {
  setPresenceSigner(null);
});

describe("quick launch pad: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s (no jobs picked: the empty state)", (state, privacy) => {
    withJobs();
    renderWidget(
      def,
      { state, data: health.data, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Quick launch pad" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.queryByText(EMPTY_TEXT)).not.toBeInTheDocument();
      return;
    }
    expect(within(panel).getByText(EMPTY_TEXT)).toBeInTheDocument();
    expect(within(panel).getByText(/choose up to 6/)).toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "picked jobs show as buttons at privacy %s (titles are fixed labels; no private value)",
    async (privacy) => {
      withJobs();
      renderCard(def, health, privacy, { settings: picks("full-tests", "soak") });
      const list = await screen.findByRole("list", { name: "Saved jobs to start" });
      await within(list).findByRole("button", { name: "Full test run" });
      const buttons = within(list).getAllByRole("button");
      expect(buttons.map((b) => b.textContent)).toEqual(["Full test run", "Real-agent soak"]);
      expect(buttons.every((b) => !(b as HTMLButtonElement).disabled)).toBe(true);
      expect(privateLeaks(["Mission Control", LAUNCH_REPO])).toEqual([]);
    },
  );
});

describe("quick launch pad: buttons", () => {
  it("a picked job the launcher no longer offers is greyed out with one line", async () => {
    withJobs([SOAK]);
    renderCard(def, health, "off", { settings: picks("soak", "release-checks") });
    expect(await screen.findByText(GONE_TEXT)).toBeInTheDocument();
    const gone = screen.getByRole("button", { name: GONE_LABEL });
    expect(gone).toBeDisabled();
    expect(gone).toHaveAccessibleDescription(GONE_TEXT);
    expect(screen.queryByText("release-checks")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Real-agent soak" })).toBeEnabled();
    expect(screen.getAllByText(GONE_TEXT)).toHaveLength(1);
  });

  it("a read that finds no saved jobs clears the settings' choices (no stale jobs offered)", async () => {
    setOfferedJobs([SOAK]);
    withJobs([]);
    renderCard(def, health, "off", { settings: picks("soak") });
    expect(await screen.findByText(GONE_TEXT)).toBeInTheDocument();
    expect(jobOptions()).toEqual([{ value: "", label: NONE_LABEL }]);
  });

  it("while the jobs are read the buttons wait, and none is called gone", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          settings: { repos: [{ id: LAUNCH_REPO, name: "Mission Control", path: null }] },
        }),
      }),
      http.post(`${AGENTS_BASE}/api/agents/launch/options`, () => new Promise<never>(() => undefined)),
    );
    renderCard(def, health, "off", { settings: picks("soak") });
    expect(await screen.findByText(READING_TEXT)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: WAITING_LABEL })).toBeDisabled();
    expect(screen.queryByRole("button", { name: GONE_LABEL })).not.toBeInTheDocument();
    expect(screen.queryByText("soak")).not.toBeInTheDocument();
    expect(screen.queryByText(GONE_TEXT)).not.toBeInTheDocument();
  });

  it("the collector down: one plain sentence, and no job is called gone", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, { detail: { error: "collector down", message: "down" } }, 503),
      ),
    );
    renderCard(def, health, "off", { settings: picks("soak") });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The collector is not running. Start it and try again.",
    );
    expect(screen.getByRole("button", { name: WAITING_LABEL })).toBeDisabled();
    expect(screen.queryByText(GONE_TEXT)).not.toBeInTheDocument();
  });

  it("no launch repo set up: says so", async () => {
    server.use(...agentsHandlers({ launches: launchesBody() }));
    renderCard(def, health, "off", { settings: picks("soak") });
    expect(await screen.findByText(NO_REPO_TEXT)).toBeInTheDocument();
    expect(screen.queryByText(GONE_TEXT)).not.toBeInTheDocument();
  });

  it("each picked job appears once, in button order", () => {
    expect(pickedJobs(picks("soak", "", "soak", "full-tests"))).toEqual(["soak", "full-tests"]);
    expect(pickedJobs({ job1: "NOT VALID", job2: 5, job3: "soak" })).toEqual(["soak"]);
    expect(pickedJobs(null)).toEqual([]);
  });
});

describe("quick launch pad: never a start without Windows Hello", () => {
  it("a button opens the job form on that job; nothing is prepared until Review", async () => {
    const user = userEvent.setup();
    withJobs();
    const prepares = route("prepare", (request) => signedJson(request, PREPARED));
    renderCard(def, health, "off", { settings: picks("soak", "full-tests") });
    await user.click(await screen.findByRole("button", { name: "Full test run" }));
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    expect(within(dialog).getByRole("radio", { name: "Full test run" })).toBeChecked();
    expect(prepares).toEqual([]);
    await waitFor(() => {
      expect(within(dialog).getByRole("button", { name: "Review the job" })).toBeEnabled();
    });
    await user.click(within(dialog).getByRole("button", { name: "Review the job" }));
    const hello = await screen.findByRole("dialog", { name: "Start Full test run?" });
    expect(within(hello).getByText(/exactly what Windows Hello is asked to approve/)).toBeInTheDocument();
    expect(prepares).toHaveLength(1);
    expect(prepares[0]).toMatchObject({ job_id: "full-tests", repo: LAUNCH_REPO, params: { commit: C1 } });
  });

  it.each([
    ["Enter", "{Enter}"],
    ["Space", " "],
  ])("from the keyboard (%s) the same: the job form, nothing prepared", async (_name, key) => {
    const user = userEvent.setup();
    withJobs();
    const prepares = route("prepare", (request) => signedJson(request, PREPARED));
    renderCard(def, health, "off", { settings: picks("full-tests") });
    (await screen.findByRole("button", { name: "Full test run" })).focus();
    await user.keyboard(key);
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    expect(within(dialog).getByRole("radio", { name: "Full test run" })).toBeChecked();
    expect(prepares).toEqual([]);
  });

  it("a double-click never opens two job forms and prepares nothing", async () => {
    const user = userEvent.setup();
    withJobs();
    const prepares = route("prepare", (request) => signedJson(request, PREPARED));
    const commits = route("commit", (request) => signedJson(request, { ok: true }));
    renderCard(def, health, "off", { settings: picks("full-tests") });
    const button = await screen.findByRole("button", { name: "Full test run" });
    await user.dblClick(button);
    // the second click lands outside the dialog the first opened, which closes it (as any Radix dialog does): never two
    // forms, never a prepare; a single click afterwards opens the form as usual
    await waitFor(() => {
      expect(screen.queryAllByRole("dialog", { name: "Saved jobs" }).length).toBeLessThanOrEqual(1);
    });
    expect(prepares).toEqual([]);
    expect(commits).toEqual([]);
    if (screen.queryByRole("dialog", { name: "Saved jobs" }) === null) await user.click(button);
    expect(await screen.findAllByRole("dialog", { name: "Saved jobs" })).toHaveLength(1);
    expect(prepares).toEqual([]);
    expect(commits).toEqual([]);
  });

  it("Hello refused: nothing is committed", async () => {
    const user = userEvent.setup();
    withJobs();
    route("prepare", (request) => signedJson(request, PREPARED));
    const commits = route("commit", (request) => signedJson(request, { ok: true }));
    setPresenceSigner(signer(() => Promise.reject(new PresenceError("cancelled"))));
    renderCard(def, health, "off", { settings: picks("full-tests") });
    await user.click(await screen.findByRole("button", { name: "Full test run" }));
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    await waitFor(() => {
      expect(within(dialog).getByRole("button", { name: "Review the job" })).toBeEnabled();
    });
    await user.click(within(dialog).getByRole("button", { name: "Review the job" }));
    const hello = await screen.findByRole("dialog", { name: "Start Full test run?" });
    await user.click(within(hello).getByRole("button", { name: "Approve with Windows Hello" }));
    expect(await within(hello).findByText(HELLO_REFUSED_TEXT)).toBeInTheDocument();
    expect(commits).toEqual([]);
  });

  it("Hello approved: the commit carries Hello's signature over the summary, then the dialog closes", async () => {
    const user = userEvent.setup();
    withJobs();
    route("prepare", (request) => signedJson(request, PREPARED));
    const commits = route("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    const signed: Uint8Array[] = [];
    setPresenceSigner(
      signer((_purpose, message) => {
        signed.push(message);
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    renderCard(def, health, "off", { settings: picks("full-tests") });
    await user.click(await screen.findByRole("button", { name: "Full test run" }));
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    await waitFor(() => {
      expect(within(dialog).getByRole("button", { name: "Review the job" })).toBeEnabled();
    });
    await user.click(within(dialog).getByRole("button", { name: "Review the job" }));
    const hello = await screen.findByRole("dialog", { name: "Start Full test run?" });
    await user.click(within(hello).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    const hash = createHash("sha256").update(SUMMARY).digest("hex");
    expect(new TextDecoder().decode(signed[0])).toBe(`${LAUNCH_ID}\0${"d".repeat(32)}\0${hash}`);
    expect(commits).toEqual([{ launch_id: LAUNCH_ID, nonce: "d".repeat(32), signature: "c2lnbmF0dXJl" }]);
  });
});

describe("quick launch pad: settings", () => {
  it("six buttons, each 'None' or a saved job the pad has read", async () => {
    const user = userEvent.setup();
    withJobs();
    server.use(
      http.get("http://127.0.0.1:8000/api/widget-settings", () =>
        Response.json({ settings: {}, defaults: {} }),
      ),
    );
    renderCard(def, health, "off", { settings: picks("soak") });
    await screen.findByRole("button", { name: "Real-agent soak" });
    await user.click(screen.getByRole("button", { name: "Quick launch pad settings" }));
    const dialog = await screen.findByRole("dialog", { name: "Quick launch pad settings" });
    const selects = await within(dialog).findAllByRole("combobox");
    expect(selects).toHaveLength(6);
    expect(selects[0]).toHaveAccessibleName("Button 1");
    expect(selects[0]).toHaveValue("soak");
    expect(
      within(selects[1] as HTMLElement)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual([NONE_LABEL, "Real-agent soak", "Full test run"]);
  });

  it("the schema: empty by default, a job id or empty per button, nothing else", () => {
    expect(quickLaunchSettingsSchema.parse(undefined)).toEqual(picks());
    expect(quickLaunchSettingsSchema.parse({ job1: "soak" })).toMatchObject({ job1: "soak", job2: "" });
    expect(quickLaunchSettingsSchema.safeParse({ job1: "Not A Job" }).success).toBe(false);
    expect(quickLaunchSettingsSchema.safeParse({ job1: "x".repeat(41) }).success).toBe(false);
  });

  it("the options: 'None' alone until jobs are read", () => {
    expect(jobOptions()).toEqual([{ value: "", label: NONE_LABEL }]);
    setOfferedJobs([SOAK]);
    expect(jobOptions()).toEqual([
      { value: "", label: NONE_LABEL },
      { value: "soak", label: "Real-agent soak" },
    ]);
  });
});

/* wi-h2: each button is a tile with an icon by the job's kind, its name and a clamped line of what it does. */

const RESTART: Job = {
  id: "restart-collector",
  title: "Restart collector",
  version: "e".repeat(64),
  env: "real",
  where: "special",
  special: "collector-restart",
  params: [],
};

const tileOf = (button: HTMLElement) => button.closest("li") as HTMLElement;

describe("quick launch pad: tiles (wi-h2)", () => {
  it.each([
    [
      "the restart special kind, whatever its id",
      { id: "anything", special: "collector-restart" },
      "restart",
    ],
    ["the restart by its usual id", { id: "restart-collector", special: "collector-restart" }, "restart"],
    ["a soak", { id: "soak" }, "check"],
    ["a test run", { id: "full-tests" }, "check"],
    ["one test", { id: "test" }, "check"],
    ["checks", { id: "release-checks" }, "check"],
    ["a check", { id: "nightly-check-2" }, "check"],
    ["a smoke run", { id: "smoke" }, "check"],
    ["a verify run", { id: "verify" }, "check"],
    ["a lint run", { id: "lint" }, "check"],
    ["a word that only contains 'test'", { id: "contest" }, "play"],
    ["'testing' is not 'tests'", { id: "testing-tool" }, "play"],
    ["a restart-looking id without the special kind", { id: "restart-collector" }, "play"],
    ["anything else", { id: "build-docs" }, "play"],
  ] as const)("icon rule: %s", (_name, job, kind) => {
    expect(jobIconKind(job as Pick<Job, "id" | "special">)).toBe(kind);
  });

  it("a tile: the job's name, its line as the title and description, and the icon of its kind", async () => {
    withJobs([SOAK, FULL, RESTART]);
    renderCard(def, health, "off", { settings: picks("soak", "restart-collector", "full-tests") });
    const list = await screen.findByRole("list", { name: "Saved jobs to start" });
    const restart = await within(list).findByRole("button", { name: RESTART_TITLE });
    expect(restart).toHaveAccessibleDescription(RESTART_BLURB);
    expect(restart).toHaveAttribute("title", `${RESTART_TITLE}: ${RESTART_BLURB}`);
    expect(tileOf(restart).querySelector("[data-icon]")).toHaveAttribute("data-icon", "restart");
    const soak = within(list).getByRole("button", { name: "Real-agent soak" });
    expect(soak).toHaveAccessibleDescription(jobBlurb(SOAK));
    expect(soak).toHaveAttribute("title", `Real-agent soak: ${jobBlurb(SOAK)}`);
    expect(tileOf(soak).querySelector("[data-icon]")).toHaveAttribute("data-icon", "check");
    // the line is on screen once, in full (CSS clamps it to two lines; nothing is cut off in the text)
    expect(within(tileOf(soak)).getByText(jobBlurb(SOAK))).toBeInTheDocument();
    // the icon is decorative: the button's name is the job's name alone
    expect(
      within(list)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Real-agent soak", RESTART_TITLE, "Full test run"]);
    expect(within(list).getAllByRole("listitem")).toHaveLength(3);
  });

  it("a long line stays whole in the title and the description (the clamp never cuts the text)", async () => {
    const long: Job = { ...FULL, id: "long-job", title: "A job with a rather long name that wraps" };
    withJobs([long]);
    renderCard(def, health, "off", { settings: picks("long-job") });
    const button = await screen.findByRole("button", { name: long.title });
    const blurb = jobBlurb(long);
    expect(button).toHaveAttribute("title", `${long.title}: ${blurb}`);
    expect(button).toHaveAccessibleDescription(blurb);
    expect(tileOf(button).querySelector("[data-icon]")).toHaveAttribute("data-icon", "play");
  });

  it("the empty state: a short line and where to add buttons", async () => {
    withJobs();
    server.use(
      http.get("http://127.0.0.1:8000/api/widget-settings", () =>
        Response.json({ settings: {}, defaults: {} }),
      ),
    );
    renderCard(def, health, "off");
    expect(await screen.findByText(EMPTY_TEXT)).toHaveTextContent("No buttons yet");
    expect(screen.getByText(EMPTY_HINT)).toHaveTextContent(/this card's settings \(the gear/);
    expect(screen.queryByRole("list", { name: "Saved jobs to start" })).not.toBeInTheDocument();
    // the settings it names are there
    expect(screen.getByRole("button", { name: "Quick launch pad settings" })).toBeInTheDocument();
  });

  it("no launch repo: one tile-shaped placeholder with the sentence, and no job button", async () => {
    server.use(...agentsHandlers({ launches: launchesBody() }));
    renderCard(def, health, "off", { settings: picks("soak", "full-tests") });
    const list = await screen.findByRole("list", { name: "Saved jobs to start" });
    expect(await within(list).findByText(NO_REPO_TEXT)).toBeInTheDocument();
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    expect(within(list).queryAllByRole("button")).toEqual([]);
  });

  it("a job no longer offered: a placeholder tile with its sentence and no icon", async () => {
    withJobs([SOAK]);
    renderCard(def, health, "off", { settings: picks("release-checks") });
    const gone = await screen.findByRole("button", { name: GONE_LABEL });
    expect(within(tileOf(gone)).getByText(GONE_TEXT)).toBeInTheDocument();
    // the one-line name and the sentence are whole in the placeholder's title (never cut off silently)
    expect(tileOf(gone)).toHaveAttribute("title", `${GONE_LABEL}: ${GONE_TEXT}`);
    expect(tileOf(gone).querySelector("[data-icon]")).toBeNull();
  });

  it.each(["off", "semi", "full"] as const)(
    "privacy %s: the same names, lines and titles (fixed labels), and nothing private",
    async (privacy) => {
      withJobs([SOAK, RESTART]);
      renderCard(def, health, privacy, { settings: picks("soak", "restart-collector") });
      const soak = await screen.findByRole("button", { name: "Real-agent soak" });
      expect(soak).toHaveAttribute("title", `Real-agent soak: ${jobBlurb(SOAK)}`);
      expect(soak).toHaveAccessibleDescription(jobBlurb(SOAK));
      expect(screen.getByRole("button", { name: RESTART_TITLE })).toHaveAttribute(
        "title",
        `${RESTART_TITLE}: ${RESTART_BLURB}`,
      );
      expect(privateLeaks(["Mission Control", LAUNCH_REPO])).toEqual([]);
    },
  );

  it("a tile opens the job form by click and from the keyboard", async () => {
    const user = userEvent.setup();
    withJobs([SOAK, RESTART]);
    renderCard(def, health, "off", { settings: picks("restart-collector", "soak") });
    await user.click(await screen.findByRole("button", { name: RESTART_TITLE }));
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    expect(within(dialog).getByRole("radio", { name: RESTART_TITLE })).toBeChecked();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    // from one tile, Tab moves to the next, and Enter opens it
    screen.getByRole("button", { name: RESTART_TITLE }).focus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Real-agent soak" })).toHaveFocus();
    await user.keyboard("{Enter}");
    const again = await screen.findByRole("dialog", { name: "Saved jobs" });
    expect(within(again).getByRole("radio", { name: "Real-agent soak" })).toBeChecked();
  });
});
