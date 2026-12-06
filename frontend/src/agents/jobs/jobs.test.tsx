import { createHash } from "node:crypto";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Prepared } from "@/api/agents";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  DETAIL_RUN_ID,
  LAUNCH_ID,
  LAUNCH_REPO,
  launchesBody,
  launchItem,
  launchRequest,
  REQUEST_ID,
  runDetailBody,
  runDetailHandler,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "../AgentsPage";
import { LaunchRequestList } from "../LaunchRequests";
import { RunDetailPanel } from "../RunDetail";
import type { Job, JobValue, RestartFacts } from "./api";
import { JobForm } from "./JobForm";
import { JobsDialog, LOCKED_TEXT, NO_JOBS_TEXT } from "./JobsDialog";
import { APP_PORT_PENDING_TEXT, JOB_REQUEST_UNREADABLE_TEXT, REAL_PROFILE_TEXT } from "./model";

/* C1b: the saved jobs' list, form, prepare and Hello step, the job request's pre-fill, and the run detail's result. */

const C1 = "c1".repeat(20);
const C2 = "c2".repeat(20);
const TEMPLATE_COMMIT = "0123456789abcdef0123" + "456789abcdef01234567";
const NO_PORT = "The app isn't running, so the soak has no port to watch.";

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
  params: [{ name: "commit", type: "commit", choices: [C1, C2] }],
};
const EVERY: Job = {
  id: "every-kind",
  title: "Every kind",
  version: "e".repeat(64),
  env: "sandbox",
  where: "worktree",
  params: [
    { name: "rounds", type: "int", min: 2, max: 9, default: 3 },
    { name: "level", type: "choice", choices: ["low", "high"], default: "high" },
    { name: "keep_going", type: "bool", default: false },
    { name: "commit", type: "commit", choices: [C1, C2] },
    { name: "api", type: "app_port" },
  ],
};

/** A soak's summary, line by line as the launcher builds it. */
const SOAK_SUMMARY = [
  "Job: Real-agent soak (soak), version 555555555555; a saved job, no model",
  "Template source: HEAD @ 0123456789ab",
  "Changed since last launch: first launch",
  "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
  `Code: the dashboard's committed code at ${TEMPLATE_COMMIT}, exported blob by blob (each checked against the commit, read-only) into a private folder (deleted at the end); never the working tree`,
  "Folder: %LOCALAPPDATA%\\MissionControl\\launch\\job-1\\code",
  "Environment: real. Runs with your real profile: it can read the app secret (USERPROFILE, LOCALAPPDATA and APPDATA are yours; the rest is built new from an allowlist)",
  "The interpreter and its packages (the venv below) are not pinned by any commit",
  "Params: minutes 59; api 8123 (the app's port: found from its own signed request, checked with a signed health answer)",
  "Command 1 (soak; check json_summary; in .; timeout 3840 s = minutes x 60 s + 300 s):",
  "  > python.exe -I -S tools/agents_soak.py --minutes 59 --api http://127.0.0.1:8123 --out summary-0.json",
  "Time: the commands' timeouts 3840 s plus 300 s; wall limit 7200 s; at most 3 launched runs at once (this one counts)",
  "Results: exit codes, counts and the job's summary file (allowlisted numbers only, read then deleted); output is never kept",
].join("\n");

function prepared(summary = SOAK_SUMMARY): Prepared {
  return {
    ok: true,
    launch_id: LAUNCH_ID,
    nonce: "d".repeat(32),
    summary,
    summary_sha256: createHash("sha256").update(summary).digest("hex"),
    expires_in_s: 300,
    may_run_commands: true,
    presence: true,
  };
}

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

/** POST /api/agents/launch/<action>: answers with `answer`, recording each body. */
function route(action: "options" | "prepare" | "commit", answer: (request: Request) => Promise<Response>) {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/launch/${action}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()));
      return answer(request);
    }),
  );
  return bodies;
}

const refusal = (status: number, error: string, message: string) => (request: Request) =>
  signedJson(request, { detail: { error, message } }, status);

function options(jobs: unknown[] = [SOAK, FULL]) {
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

beforeEach(() => {
  resetStores();
  mockApi();
  server.use(...agentsHandlers());
});

afterEach(() => {
  setPresenceSigner(null);
});

/** Waits until the jobs are listed (Review is enabled), then clicks Review. */
async function review(user: ReturnType<typeof userEvent.setup>) {
  const dialog = await screen.findByRole("dialog", { name: /Saved jobs|Review the job request/ });
  await waitFor(() => {
    expect(within(dialog).getByRole("button", { name: "Review the job" })).toBeEnabled();
  });
  await user.click(within(dialog).getByRole("button", { name: "Review the job" }));
  return dialog;
}

function renderDialog(props: Partial<Parameters<typeof JobsDialog>[0]> = {}) {
  const closed: string[] = [];
  renderApp(
    <JobsDialog
      repos={[LAUNCH_REPO]}
      presence
      onClose={() => closed.push("close")}
      onStarted={() => closed.push("started")}
      {...props}
    />,
  );
  return closed;
}

/** The form alone, holding its values (as the dialog does). */
function FormHarness({
  job,
  locked = false,
  problem = null,
}: {
  job: Job;
  locked?: boolean;
  problem?: string | null;
}) {
  const [values, setValues] = useState<Record<string, JobValue>>({
    rounds: 3,
    level: "high",
    keep_going: false,
    commit: C1,
    minutes: 60,
  });
  return (
    <>
      <JobForm job={job} values={values} onChange={setValues} locked={locked} appPortProblem={problem} />
      <output data-testid="values">{JSON.stringify(values)}</output>
    </>
  );
}

const shown = () => JSON.parse(screen.getByTestId("values").textContent) as Record<string, JobValue>;

describe("the job form", () => {
  it("steps a whole number within its bounds, from its default, by buttons and keys", async () => {
    const user = userEvent.setup();
    renderApp(<FormHarness job={EVERY} />);
    const rounds = screen.getByRole("spinbutton", { name: /Rounds/ });
    expect(rounds).toHaveAttribute("aria-valuenow", "3");
    expect(rounds).toHaveAttribute("aria-valuemin", "2");
    expect(rounds).toHaveAttribute("aria-valuemax", "9");
    expect(screen.getByText("(2–9)")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Rounds: one less" }));
    expect(shown()["rounds"]).toBe(2);
    const less = screen.getByRole("button", { name: "Rounds: one less" });
    expect(less).toHaveAttribute("aria-disabled", "true"); // at the bottom
    await user.click(less); // does nothing, and keeps the focus (it isn't dropped to the page)
    expect(shown()["rounds"]).toBe(2);
    expect(less).toHaveFocus();
    await user.click(rounds);
    await user.keyboard("{End}");
    expect(shown()["rounds"]).toBe(9);
    expect(screen.getByRole("button", { name: "Rounds: one more" })).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{ArrowUp}{PageUp}"); // never past the top
    expect(shown()["rounds"]).toBe(9);
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(shown()["rounds"]).toBe(7);
    await user.keyboard("{PageDown}{Home}");
    expect(shown()["rounds"]).toBe(2);
    await user.keyboard("{ArrowUp}{ArrowLeft}{ArrowRight}x");
    expect(shown()["rounds"]).toBe(3); // Left / Right move the caret (wi-h1), and a letter does nothing
    expect(screen.queryByRole("button", { name: "Rounds: +10" })).toBeNull(); // a narrow range: ones only
  });

  it("has ten-at-a-time buttons for a wide range, clamped to it", async () => {
    const user = userEvent.setup();
    renderApp(<FormHarness job={SOAK} />);
    await user.click(screen.getByRole("button", { name: "Minutes: +10" }));
    expect(shown()["minutes"]).toBe(70);
    for (let i = 0; i < 5; i += 1) await user.click(screen.getByRole("button", { name: "Minutes: +10" }));
    expect(shown()["minutes"]).toBe(110);
    expect(screen.getByRole("button", { name: "Minutes: +10" })).toHaveAttribute("aria-disabled", "true");
    await user.click(screen.getByRole("button", { name: "Minutes: one less" }));
    expect(shown()["minutes"]).toBe(109);
  });

  it("offers a choice's labels, a switch for true/false and the offered commits newest first", async () => {
    const user = userEvent.setup();
    renderApp(<FormHarness job={EVERY} />);
    const level = screen.getByRole("combobox", { name: "Level" });
    expect(
      within(level)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["low", "high"]);
    expect(level).toHaveValue("high");
    await user.selectOptions(level, "low");
    expect(shown()["level"]).toBe("low");
    const keep = screen.getByRole("switch", { name: "Keep going" });
    expect(keep).not.toBeChecked();
    await user.click(keep);
    expect(shown()["keep_going"]).toBe(true);
    const commit = screen.getByRole("combobox", { name: "Commit" });
    expect(
      within(commit)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["c1c1c1c1c1c1 (newest)", "c2c2c2c2c2c2"]);
    await user.selectOptions(commit, C2);
    expect(shown()["commit"]).toBe(C2);
  });

  it("shows the app port read-only: found at review, or the API's sentence when the app isn't found", () => {
    const { rerender } = renderApp(<FormHarness job={SOAK} />);
    expect(screen.getByText(APP_PORT_PENDING_TEXT)).toBeInTheDocument();
    expect(screen.getByText(REAL_PROFILE_TEXT)).toBeInTheDocument();
    rerender(<FormHarness job={SOAK} problem={NO_PORT} />);
    expect(screen.getByText(NO_PORT)).toHaveAttribute("role", "alert");
    expect(screen.queryByText(APP_PORT_PENDING_TEXT)).toBeNull();
  });

  it("locks every field for a request's values, and says when no commit can be picked", () => {
    renderApp(<FormHarness job={EVERY} locked />);
    expect(screen.getByRole("spinbutton", { name: /Rounds/ })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("spinbutton", { name: /Rounds/ })).toHaveAttribute("tabindex", "-1");
    fireEvent.keyDown(screen.getByRole("spinbutton", { name: /Rounds/ }), { key: "End" });
    expect(shown()["rounds"]).toBe(3);
    for (const name of [/one less/, /one more/]) expect(screen.getByRole("button", { name })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Level" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Commit" })).toBeDisabled();
    expect(screen.getByRole("switch", { name: "Keep going" })).toBeDisabled();
  });

  it("says when a job has nothing to choose or no commits to pick", () => {
    renderApp(
      <>
        <JobForm job={{ ...FULL, params: [] }} values={{}} onChange={() => undefined} />
        <JobForm
          job={{ ...FULL, id: "x", params: [{ name: "commit", type: "commit", choices: [] }] }}
          values={{}}
          onChange={() => undefined}
        />
      </>,
    );
    expect(screen.getByText("This job has nothing to choose.")).toBeInTheDocument();
    expect(screen.getByText("No commits to pick from.")).toBeInTheDocument();
  });
});

describe("the saved jobs dialog", () => {
  it("has no free-text input anywhere: only radios, selects, a switch and numeric steppers", async () => {
    options([EVERY, SOAK, FULL]);
    renderDialog();
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    const rounds = await within(dialog).findByRole("spinbutton", { name: /Rounds/ });
    // wi-h1: the stepper's field takes typing, but only a clamped whole number ever leaves it (Stepper.test.tsx)
    expect(rounds).toHaveAttribute("inputmode", "numeric");
    const typed = dialog.querySelectorAll(
      'textarea, [contenteditable]:not([contenteditable="false"]), input:not([type="radio"]):not([type="checkbox"]):not([role="spinbutton"][inputmode="numeric"])',
    );
    expect(typed).toHaveLength(0);
    expect(within(dialog).queryAllByRole("textbox")).toHaveLength(0);
    expect(within(dialog).getAllByRole("radio")).toHaveLength(3);
  });

  it("lists each job with its title and one plain line, and picking one shows its own fields", async () => {
    const user = userEvent.setup();
    const asked = options();
    renderDialog();
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    const soak = await within(dialog).findByRole("radio", { name: "Real-agent soak" });
    expect(soak).toBeChecked(); // the first job
    expect(soak).toHaveAccessibleDescription(/^Watches the running app/);
    expect(within(dialog).getByRole("radio", { name: "Full test run" })).toHaveAccessibleDescription(
      /^Runs the full pytest suite in a new worktree at the commit you pick/,
    );
    expect(within(dialog).getByRole("spinbutton", { name: /Minutes/ })).toHaveAttribute(
      "aria-valuenow",
      "60",
    );
    expect(within(dialog).queryByRole("combobox", { name: "Commit" })).toBeNull();
    await user.click(
      within(dialog).getByText(/^Runs the full pytest suite in a new worktree at the commit you pick/),
    ); // anywhere on its card
    expect(within(dialog).getByRole("combobox", { name: "Commit" })).toHaveValue(C1);
    expect(within(dialog).queryByRole("spinbutton")).toBeNull();
    expect(within(dialog).queryByText(REAL_PROFILE_TEXT)).toBeNull(); // a sandbox job
    expect(asked).toEqual([{ repo: LAUNCH_REPO, privacy: "off" }]);
  });

  it("sends a changed commit pick in the prepare body (an offered commit only)", async () => {
    const user = userEvent.setup();
    options();
    const prepares = route("prepare", (request) => signedJson(request, prepared()));
    renderDialog({ initialJob: "full-tests" });
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    const commit = await within(dialog).findByRole("combobox", { name: "Commit" });
    expect(commit).toHaveValue(C1); // the newest first
    await user.selectOptions(commit, C2);
    await review(user);
    await screen.findByRole("dialog", { name: "Start Full test run?" });
    expect(prepares).toEqual([
      {
        job_id: "full-tests",
        repo: LAUNCH_REPO,
        params: { commit: C2 },
        template_version: FULL.version,
        template_commit: TEMPLATE_COMMIT,
        privacy: "off",
      },
    ]);
  });

  it("prepares the chosen values and shows the job's summary verbatim, the found port and the real profile", async () => {
    const user = userEvent.setup();
    options();
    const prepares = route("prepare", (request) => signedJson(request, prepared()));
    renderDialog();
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    await user.click(await within(dialog).findByRole("button", { name: "Minutes: one less" }));
    await user.click(within(dialog).getByRole("button", { name: "Review the job" }));
    const hello = await screen.findByRole("dialog", { name: "Start Real-agent soak?" });
    expect(prepares).toEqual([
      {
        job_id: "soak",
        repo: LAUNCH_REPO,
        params: { minutes: 59 }, // never the app port: prepare fills it
        template_version: SOAK.version,
        template_commit: TEMPLATE_COMMIT,
        privacy: "off",
      },
    ]);
    await user.click(within(hello).getByRole("button", { name: /^Full summary/ })); // wi-i: starts collapsed
    const region = within(hello).getByRole("region", { name: "Launch summary" });
    const text = region.textContent;
    for (const line of SOAK_SUMMARY.split("\n")) {
      const at = line.indexOf(": ");
      // a key/value line is drawn as its key and its value; every character of each is there, in order
      const parts = at > 0 && !line.startsWith("  > ") ? [line.slice(0, at), line.slice(at + 2)] : [line];
      for (const part of parts) expect(text).toContain(part);
    }
    expect(within(hello).getByText("App port: 8123 (found automatically)")).toBeInTheDocument();
    expect(within(hello).getByText(REAL_PROFILE_TEXT)).toBeInTheDocument();
    expect(within(hello).getByRole("button", { name: "Approve with Windows Hello" })).toBeEnabled();
    await user.click(within(hello).getByRole("button", { name: "Cancel" }));
    expect(await screen.findByRole("dialog", { name: "Saved jobs" })).toBeInTheDocument(); // back to the job
    expect(screen.getByRole("spinbutton", { name: /Minutes/ })).toHaveAttribute("aria-valuenow", "59"); // kept
  });

  it("signs exactly the summary it showed and commits the launch", async () => {
    const user = userEvent.setup();
    options();
    route("prepare", (request) => signedJson(request, prepared()));
    const commits = route("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    const signed: Uint8Array[] = [];
    setPresenceSigner(
      signerWith((_purpose, message) => {
        signed.push(message);
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    const closed = renderDialog();
    await review(user);
    const hello = await screen.findByRole("dialog", { name: "Start Real-agent soak?" });
    // wi-i R-I-4: through JobsDialog, with the headline shown and the full summary collapsed
    expect(hello.querySelector("[data-summary-headline]")).not.toBeNull();
    expect(within(hello).getByRole("button", { name: /^Full summary/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    await user.click(within(hello).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(closed).toEqual(["started"]);
    });
    const hash = createHash("sha256").update(SOAK_SUMMARY).digest("hex");
    expect(new TextDecoder().decode(signed[0])).toBe(`${LAUNCH_ID}\0${"d".repeat(32)}\0${hash}`);
    expect(commits).toEqual([{ launch_id: LAUNCH_ID, nonce: "d".repeat(32), signature: "c2lnbmF0dXJl" }]);
  });

  it.each([
    [
      409,
      "wall too short",
      "The commands' timeouts (6900 s) plus 300 s are more than the wall limit (7200 s): raise the wall limit in Settings -> Launch & approvals.",
    ],
    [409, "limit reached", "At most 3 launched runs at once: stop one or wait."],
    [400, "invalid params", "minutes is a whole number from 1 to 110."],
    [409, "version mismatch", "The job at that ref is not the version asked for."],
    [409, "export refused", "The export at the ref holds a file the launcher refuses."],
    [409, "not the dashboard", "Saved jobs run only in the dashboard's own launch repo."],
  ])("shows a %s %s refusal as the API's own sentence", async (status, error, message) => {
    const user = userEvent.setup();
    options();
    route("prepare", refusal(status, error, message));
    renderDialog();
    await review(user);
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByRole("dialog", { name: /^Start/ })).toBeNull();
  });

  it("shows no app port in the port's place, and clears it when the values change", async () => {
    const user = userEvent.setup();
    options();
    route("prepare", refusal(409, "no app port", NO_PORT));
    renderDialog();
    const dialog = await review(user);
    expect(await within(dialog).findByText(NO_PORT)).toHaveAttribute("role", "alert");
    expect(within(dialog).getAllByRole("alert")).toHaveLength(1); // said once, where the port goes
    await user.click(within(dialog).getByRole("button", { name: "Minutes: one more" }));
    expect(within(dialog).getByText(APP_PORT_PENDING_TEXT)).toBeInTheDocument();
  });

  it("says when the jobs can't be read, when there are none, and never prepares then", async () => {
    route("options", refusal(503, "collector down", "the collector is not running"));
    renderDialog();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The collector is not running. Start it and try again.",
    );
    expect(screen.getByRole("button", { name: "Review the job" })).toBeDisabled();
  });

  it("says a failed repo's sentence rather than another repo's empty answer", async () => {
    route("options", async (request) => {
      const { repo } = JSON.parse(await request.clone().text()) as { repo: string };
      return repo === LAUNCH_REPO
        ? refusal(503, "collector down", "the collector is not running")(request)
        : signedJson(request, { ok: true, templates: [], briefs: null, settings_approved: true, jobs: [] });
    });
    renderDialog({ repos: [LAUNCH_REPO, "h:other"] });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The collector is not running. Start it and try again.",
    );
    expect(screen.queryByText(NO_JOBS_TEXT)).toBeNull();
  });

  it("says when the template ref has no saved jobs", async () => {
    options([]);
    renderDialog();
    expect(await screen.findByText(NO_JOBS_TEXT)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review the job" })).toBeDisabled();
  });

  it("opens from the Launched card's Saved jobs button", async () => {
    const user = userEvent.setup();
    options();
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Mission Control", path: null }] },
        }),
      }),
    );
    renderApp(<AgentsPage />);
    const region = await screen.findByRole("region", { name: "Launched" });
    await user.click(within(region).getByRole("button", { name: "Saved jobs" }));
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    expect(await within(dialog).findByRole("radio", { name: "Real-agent soak" })).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });
});

describe("a job launch request", () => {
  function rawLaunches(params: unknown = { minutes: 30 }) {
    const body = launchesBody({
      requests: [launchRequest({ template_id: "soak", brief: null, slot: null, model: null })],
      requests_on: true,
    });
    return { body, raw: { ...body, requests: body.requests.map((r) => ({ ...r, job: true, params })) } };
  }

  function serveRequest(params: unknown = { minutes: 30 }) {
    const { body, raw } = rawLaunches(params);
    server.use(http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) => signedJson(request, raw)));
    return body.requests;
  }

  async function openRequest(user: ReturnType<typeof userEvent.setup>, rowText: RegExp) {
    expect(await screen.findByText(rowText)).toBeInTheDocument(); // the job request is read
    await user.click(screen.getByRole("button", { name: "Review the request for soak" }));
    return screen.findByRole("dialog", { name: "Review the job request" });
  }

  it("opens the job's values as read-only text, and Review prepares the request itself", async () => {
    const user = userEvent.setup();
    const requests = serveRequest();
    const asked = options();
    const prepares = route("prepare", (request) =>
      signedJson(request, prepared(`Requested by an agent: request ${REQUEST_ID}\n${SOAK_SUMMARY}`)),
    );
    renderApp(<LaunchRequestList requests={requests} presence receivedAt={Date.now()} />);
    const dialog = await openRequest(user, /· Minutes: 30/);
    // read-only text, not disabled controls: keyboard and screen-reader users read every value they approve
    const minutes = await within(dialog).findByText("Minutes", { selector: "dt" });
    expect(minutes.nextElementSibling).toHaveTextContent("30");
    expect(within(dialog).getByText("App port", { selector: "dt" }).nextElementSibling).toHaveTextContent(
      "found automatically when you review the job",
    );
    expect(within(dialog).queryByRole("spinbutton")).toBeNull();
    expect(within(dialog).queryByRole("combobox")).toBeNull();
    expect(within(dialog).getByText(LOCKED_TEXT)).toBeInTheDocument();
    expect(within(dialog).queryByRole("radio")).toBeNull(); // the request's job only
    expect(within(dialog).queryByText(/doesn't offer now|has no value for/)).toBeNull();
    expect(asked).toEqual([{ repo: LAUNCH_REPO, privacy: "off" }]);
    await review(user);
    const hello = await screen.findByRole("dialog", { name: "Approve this job request?" });
    expect(prepares).toEqual([{ request_id: REQUEST_ID, privacy: "off" }]);
    expect(within(hello).getByText(/Names no session/)).toBeInTheDocument(); // the claim, beside the summary
    expect(within(hello).getByText(REAL_PROFILE_TEXT)).toBeInTheDocument();
  });

  it("shows a value the job doesn't offer now as asked, and names it", async () => {
    const user = userEvent.setup();
    const requests = serveRequest({ minutes: 999 });
    options();
    renderApp(<LaunchRequestList requests={requests} presence receivedAt={Date.now()} />);
    const dialog = await openRequest(user, /· Minutes: 999/);
    expect(
      await within(dialog).findByText(
        "The agent asked for Minutes: 999, which this job doesn't offer now. The review shows exactly what it asked for, and may refuse it.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("Minutes", { selector: "dt" }).nextElementSibling).toHaveTextContent(
      "999",
    );
  });

  it("names a chosen value the request doesn't give, never showing the default as asked", async () => {
    const user = userEvent.setup();
    const requests = serveRequest({ api: 8123 });
    options();
    renderApp(<LaunchRequestList requests={requests} presence receivedAt={Date.now()} />);
    const dialog = await openRequest(user, /· Api: 8123/);
    expect(
      await within(dialog).findByText(
        "The agent's request has no value for Minutes. The review shows exactly what it asked for, and may refuse it.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("Minutes", { selector: "dt" }).nextElementSibling).toHaveTextContent(
      "not given",
    );
  });

  it("keeps Review disabled until the job facts are read", async () => {
    const user = userEvent.setup();
    const { body, raw } = rawLaunches();
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, async ({ request }) => {
        await gate;
        return signedJson(request, raw);
      }),
    );
    options();
    const prepares = route("prepare", (request) => signedJson(request, prepared()));
    renderApp(<LaunchRequestList requests={body.requests} presence receivedAt={Date.now()} />);
    const button = screen.getByRole("button", { name: "Review the request for soak" });
    expect(button).toBeDisabled(); // not yet known whether it is a job request: never the plain review
    release();
    await waitFor(() => {
      expect(button).toBeEnabled();
    });
    await user.click(button);
    expect(await screen.findByRole("dialog", { name: "Review the job request" })).toBeInTheDocument();
    expect(prepares).toEqual([]);
  });

  it("says a plain sentence for a job request whose values can't be read, and never the plain review", async () => {
    const user = userEvent.setup();
    const requests = serveRequest({ minutes: "Not a label!" }); // job: true, params unreadable
    options();
    const prepares = route("prepare", (request) => signedJson(request, prepared()));
    renderApp(<LaunchRequestList requests={requests} presence receivedAt={Date.now()} />);
    const button = screen.getByRole("button", { name: "Review the request for soak" });
    await waitFor(() => {
      expect(button).toBeEnabled();
    });
    await user.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent(JOB_REQUEST_UNREADABLE_TEXT);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(prepares).toEqual([]);
  });

  it("still reviews when the job is no longer offered (the summary says what would run)", async () => {
    const user = userEvent.setup();
    const requests = serveRequest();
    options([FULL]);
    route("prepare", refusal(404, "no template", "No such job at the template ref."));
    renderApp(<LaunchRequestList requests={requests} presence receivedAt={Date.now()} />);
    const dialog = await openRequest(user, /· Minutes: 30/);
    expect(await within(dialog).findByText(/^That job is no longer offered\./)).toBeInTheDocument();
    await review(user);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("No such job at the template ref.");
  });
});

describe("a job's run detail", () => {
  const SCRIPT_RUN = DETAIL_RUN_ID;

  function serveJobRun(
    job: Record<string, unknown> | null,
    extra: Partial<ReturnType<typeof launchItem>> = {},
    restart?: Record<string, unknown>,
    /** the run detail's own launch facts over the defaults; `listed: false` leaves the launch out of the launches list */
    { feed = {}, listed = true }: { feed?: Record<string, unknown>; listed?: boolean } = {},
  ) {
    const item = {
      ...(restart === undefined ? {} : { restart }),
      ...launchItem({
        status: "ended",
        outcome: "success",
        end_reason: "completed",
        kind: "script",
        template_id: "soak",
        elapsed_s: 3640,
        commands: [
          {
            index: 0,
            name: "soak",
            check: true,
            argv: [],
            check_kind: null,
            exit_code: 0,
            timed_out: false,
            skipped: false,
            duration_ms: 3_640_000,
            counts: {},
          },
        ],
        ...extra,
      }),
      job,
    };
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, { ...launchesBody(), launches: listed ? [item] : [] }),
      ),
      runDetailHandler(() =>
        runDetailBody({
          launch: {
            launch_id: LAUNCH_ID,
            template_id: "soak",
            template_version: "a".repeat(64),
            launched_at: "2026-11-16T10:00:00.000Z",
            ended_at: "2026-11-16T11:00:40.000Z",
            status: "ended",
            stop_by: null,
            outcome: "success",
            end_reason: "completed",
            num_turns: null,
            total_cost_usd: null,
            duration_ms: 3_640_000,
            is_error: null,
            subtype: null,
            denied: {},
            report_path: null,
            report_exists: null,
            base_commit: null,
            permission_mode: null,
            max_turns: null,
            may_run_commands: true,
            resumed_from_launch: null,
            fix_round: 0,
            brief_path: null,
            slot: null,
            pipeline_id: null,
            step: null,
            parent_launch: null,
            diff_base: null,
            snapshot_commit: null,
            verdict: null,
            findings: null,
            fix_status: null,
            fixed: null,
            skipped: null,
            kind: "script",
            checks_passed: true,
            commands: null,
            ...feed,
          },
        }),
      ),
    );
  }

  const SOAK_FACTS = {
    id: "soak",
    env: "real",
    where: "export",
    params: { minutes: 60, api: 8123 },
    summary: {
      passed: true,
      minutes: 60,
      answers_ok: 1124,
      answers_total: 1124,
      ram_mb_max: 52.4,
      ram_mb_budget: 80,
    },
    summary_state: "ok",
  };

  it("says the result in one plain sentence and keeps the raw numbers in a closed fold", async () => {
    const user = userEvent.setup();
    serveJobRun(SOAK_FACTS);
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    const result = await screen.findByRole("region", { name: "Job result" });
    expect(
      within(result).getByText("Soak, 60 min: passed. Memory 52 MB of 80; 1,124 of 1,124 answers ok."),
    ).toBeInTheDocument();
    expect(within(result).getByText("Passed")).toBeInTheDocument();
    const fold = within(result).getByRole("button", { name: "The job's numbers" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(within(result).queryByText("ram_mb_max")).toBeNull();
    await user.click(fold);
    expect(within(result).getByText("ram_mb_max")).toBeInTheDocument();
    expect(within(result).getByText("52.4")).toBeInTheDocument();
    expect(within(result).getByText("param api")).toBeInTheDocument();
  });

  it("says a failed soak and a passed full test run in their own words", async () => {
    serveJobRun(
      {
        ...SOAK_FACTS,
        summary: {
          ...SOAK_FACTS.summary,
          passed: false,
          ram_mb_max: 91,
          answers_ok: 551,
          answers_total: 562,
        },
      },
      { outcome: "fail" },
    );
    const { unmount } = renderApp(
      <RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />,
    );
    const result = await screen.findByRole("region", { name: "Job result" });
    expect(
      within(result).getByText("Soak, 60 min: failed. Memory 91 MB of 80; 551 of 562 answers ok."),
    ).toBeInTheDocument();
    expect(within(result).getByText("Did not pass")).toBeInTheDocument();
    unmount();
    serveJobRun(
      {
        id: "full-tests",
        env: "sandbox",
        where: "worktree",
        params: { commit: C1 },
        summary: null,
        summary_state: null,
      },
      {
        template_id: "full-tests",
        commands: [
          {
            index: 0,
            name: "pytest",
            check: true,
            argv: [],
            check_kind: "pytest",
            exit_code: 0,
            timed_out: false,
            skipped: false,
            duration_ms: 840_000,
            counts: { pytest_passed: 2931, pytest_failed: 0 },
          },
        ],
      },
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    expect(await screen.findByText("Full tests: 2,931 passed, 0 failed, 14 min.")).toBeInTheDocument();
  });

  it("shows nothing for a script launch that is no job", async () => {
    serveJobRun(SOAK_FACTS);
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, {
          ...launchesBody(),
          launches: [{ ...launchItem({ kind: "script" }), job: null }],
        }),
      ),
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    expect(await screen.findByRole("button", { name: /Launched by Mission Control/ })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Job result" })).toBeNull();
  });

  /* C2u: a collector restart's run (no job facts: its restart facts carry the result) */
  const restartRun = (
    restart: Record<string, unknown>,
    extra: Partial<ReturnType<typeof launchItem>> = {},
  ) => {
    serveJobRun(null, { template_id: "restart-collector", commands: null, elapsed_s: 14, ...extra }, restart);
  };

  it("says a finished restart's word and time, with the raw facts in a closed fold", async () => {
    const user = userEvent.setup();
    restartRun({ state: "done", word: "ok", seconds: 14 });
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    const result = await screen.findByRole("region", { name: "Restart result" });
    expect(
      within(result).getByText(
        "Restarted: ok, 14 s. The collector stopped and started again through its logon task.",
      ),
    ).toBeInTheDocument();
    expect(within(result).getByText("Done")).toBeInTheDocument();
    const fold = within(result).getByRole("button", { name: "The restart's numbers" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    await user.click(fold);
    expect(within(result).getByText("helper's word")).toBeInTheDocument();
    expect(within(result).getByText("14")).toBeInTheDocument();
  });

  it("says a failed restart's plain sentence, and Restarting… while the helper has it", async () => {
    restartRun({ state: "done", word: "no health", seconds: 75 });
    const { unmount } = renderApp(
      <RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />,
    );
    const result = await screen.findByRole("region", { name: "Restart result" });
    expect(
      within(result).getByText(
        "Restart: no health, 75 s. No new collector answered in time after the logon task started. If this repeats, check 'Start the collector at logon'.",
      ),
    ).toBeInTheDocument();
    expect(within(result).getByText("Did not work")).toBeInTheDocument();
    unmount();
    restartRun(
      { state: "handed", word: null, seconds: null },
      { status: "running", outcome: null, end_reason: null },
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    const going = await screen.findByRole("region", { name: "Restart result" });
    expect(within(going).getByText("Restarting…")).toBeInTheDocument();
    expect(within(going).getByText("In progress")).toBeInTheDocument();
  });

  /* C2u fix round */
  it("shows no Stop and no script line in a running restart's Run details", async () => {
    serveJobRun(
      null,
      {
        template_id: "restart-collector",
        commands: null,
        status: "running",
        outcome: null,
        end_reason: null,
      },
      { state: "handed", word: null, seconds: null },
      {
        feed: {
          template_id: "restart-collector",
          status: "running",
          ended_at: null,
          outcome: null,
          end_reason: null,
          duration_ms: null,
          checks_passed: null,
          restart: null, // (the feed has a restart only once its result is in)
        },
      },
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    expect(await screen.findByText("Restarting…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Launched by Mission Control/ })).toBeInTheDocument();
    expect(screen.queryByText(/the any-command class/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Stop/ })).toBeNull();
  });

  it("reads a finished restart's result from the run detail feed when the launches list doesn't have it", async () => {
    serveJobRun(
      null,
      { template_id: "restart-collector", commands: null },
      { state: "done", word: "ok", seconds: 14 },
      {
        listed: false,
        feed: {
          template_id: "restart-collector",
          duration_ms: 14_000,
          checks_passed: null,
          restart: { state: "done", word: "no health", seconds: 75 },
        },
      },
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    const result = await screen.findByRole("region", { name: "Restart result" });
    expect(within(result).getByText(/^Restart: no health, 75 s\. /)).toBeInTheDocument();
    expect(screen.queryByText(/the any-command class/)).toBeNull(); // (the feed's facts mark it a restart too)
  });

  it("prefers the feed's restart facts over the launches list's", async () => {
    serveJobRun(
      null,
      { template_id: "restart-collector", commands: null },
      { state: "handed", word: null, seconds: null },
      { feed: { template_id: "restart-collector", restart: { state: "done", word: "ok", seconds: 14 } } },
    );
    renderApp(<RunDetailPanel runId={SCRIPT_RUN} onClose={() => undefined} onOpen={() => undefined} />);
    const result = await screen.findByRole("region", { name: "Restart result" });
    expect(within(result).getByText(/^Restarted: ok, 14 s\. /)).toBeInTheDocument();
  });
});

describe("a collector restart on the Launched card (C2u fix round)", () => {
  const RESTART_ID = "c2b00003-0000-4000-8000-000000000003";
  const restartItem = (restart: RestartFacts, extra: Partial<ReturnType<typeof launchItem>> = {}) => ({
    ...launchItem({ kind: "script", template_id: "restart-collector", commands: null, ...extra }),
    job: null,
    restart,
  });

  it("offers no Stop for a running restart on the Launched card (another running launch keeps its Stop)", async () => {
    server.use(
      ...agentsHandlers({
        launches: {
          ...launchesBody(),
          launches: [
            restartItem(
              { state: "handed", word: null, seconds: null },
              { launch_id: RESTART_ID, status: "running" },
            ),
            launchItem({ status: "running" }),
          ],
        },
      }),
    );
    renderApp(<AgentsPage />);
    const region = await screen.findByRole("region", { name: "Launched" });
    const rows = await within(region).findAllByRole("row");
    const restartRow = rows.find((r) => r.getAttribute("data-launch") === RESTART_ID);
    const otherRow = rows.find((r) => r.getAttribute("data-launch") === LAUNCH_ID);
    expect(restartRow).toBeDefined();
    expect(otherRow).toBeDefined();
    if (restartRow === undefined || otherRow === undefined) return;
    expect(within(restartRow).queryByRole("button", { name: /^Stop/ })).toBeNull();
    expect(within(otherRow).getByRole("button", { name: /^Stop/ })).toBeInTheDocument();
  });
});

describe("the collector restart in Saved jobs", () => {
  /** The restart option exactly as C2 serves it. */
  const RESTART = {
    id: "restart-collector",
    title: "Restart the collector",
    version: "7".repeat(64),
    env: "real",
    where: "special",
    special: "collector-restart",
    params: [],
  };
  /** Its Hello summary, line by line as the launcher builds it (shortened paths). */
  const RESTART_SUMMARY = [
    "Job: Restart the collector (restart-collector), version 777777777777; a dashboard job, no model",
    "Template source: HEAD @ 0123456789ab",
    "Changed since last launch: first launch",
    "Repository: Mission Control (id h:7a6b5c4d3e2f1a0b), the dashboard's own launch repo",
    "What happens: the collector stops; its logon task starts it again; running agents keep going (they are picked up again); the result shows on this run (for example: Restarted: ok, 14 s)",
    "Logon task: MissionControlCollector (registered and current)",
    "Nothing else runs: no commands, no params; no run is stopped (the restart is refused while one would be)",
  ].join("\n");

  it("is listed with its plain line, shows no fields, and Review shows C2's summary verbatim", async () => {
    const user = userEvent.setup();
    options([SOAK, RESTART]);
    const prepares = route("prepare", (request) => signedJson(request, prepared(RESTART_SUMMARY)));
    renderDialog();
    const dialog = await screen.findByRole("dialog", { name: "Saved jobs" });
    const restart = await within(dialog).findByRole("radio", { name: "Restart the collector" });
    expect(restart).toHaveAccessibleDescription(
      "Stops the collector and starts it again through the logon task; running agents keep going.",
    );
    await user.click(restart);
    expect(within(dialog).queryByRole("spinbutton")).toBeNull();
    expect(within(dialog).queryByText(/App port/)).toBeNull();
    expect(within(dialog).queryByText("This job has nothing to choose.")).toBeNull();
    expect(within(dialog).queryByText(REAL_PROFILE_TEXT)).toBeNull();
    await review(user);
    const hello = await screen.findByRole("dialog", { name: "Restart the collector?" });
    expect(prepares).toEqual([
      {
        job_id: "restart-collector",
        repo: LAUNCH_REPO,
        params: {},
        template_version: RESTART.version,
        template_commit: TEMPLATE_COMMIT,
        privacy: "off",
      },
    ]);
    await user.click(within(hello).getByRole("button", { name: /^Full summary/ })); // wi-i: a restart starts collapsed
    const text = within(hello).getByRole("region", { name: "Launch summary" }).textContent;
    for (const line of RESTART_SUMMARY.split("\n")) {
      const at = line.indexOf(": ");
      for (const part of at > 0 ? [line.slice(0, at), line.slice(at + 2)] : [line])
        expect(text).toContain(part);
    }
    expect(within(hello).queryByText(REAL_PROFILE_TEXT)).toBeNull();
    expect(within(hello).getByRole("button", { name: "Approve with Windows Hello" })).toBeEnabled(); // (not pressed)
  });

  it.each([
    [409, "runs would stop", "1 run would be stopped by a restart: wait for it to finish."],
    [409, "runs would stop", "2 runs would be stopped by a restart: wait for them to finish."],
    [
      409,
      "autostart off",
      "Turn on 'Start the collector at logon' first, or restart it from a Terminal tab.",
    ],
    [
      409,
      "no breakaway",
      "Windows won't let the restart helper outlive the collector (pid 4242, started 2026-11-22 09:00:00, task MissionControlCollector): restart it from a Terminal tab.",
    ],
    [
      409,
      "own setup",
      "This collector was started with its own port or secret folder; restart it from a Terminal tab.",
    ],
    [409, "restart under way", "A restart is already under way: wait for its result."],
    [
      503,
      "restart unavailable",
      "Restarting the collector from the app isn't available here: restart it from a Terminal tab.",
    ],
  ])("shows a %s %s refusal as the API's own sentence", async (status, error, message) => {
    const user = userEvent.setup();
    options([RESTART]);
    route("prepare", refusal(status, error, message));
    renderDialog();
    await review(user);
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByRole("dialog", { name: "Restart the collector?" })).toBeNull();
  });

  it.each([
    [
      409,
      "restart changed",
      "The collector or its logon task changed since the summary was shown: prepare the restart again.",
    ],
    [409, "restarting", "The collector is restarting: try again in a minute."],
    [409, "restart under way", "A restart is already under way: wait for its result."],
  ])("shows a %s %s refusal at the Hello step as the API's own sentence", async (status, error, message) => {
    const user = userEvent.setup();
    options([RESTART]);
    route("prepare", (request) => signedJson(request, prepared(RESTART_SUMMARY)));
    const commits = route("commit", refusal(status, error, message));
    setPresenceSigner(signerWith(() => Promise.resolve("c2lnbmF0dXJl")));
    const closed = renderDialog();
    await review(user);
    const hello = await screen.findByRole("dialog", { name: "Restart the collector?" });
    await user.click(within(hello).getByRole("button", { name: "Approve with Windows Hello" }));
    expect(await within(hello).findByRole("alert")).toHaveTextContent(message);
    expect(commits).toHaveLength(1);
    expect(closed).toEqual([]); // nothing started
  });
});
