import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  AUTOSTART_PROBLEMS,
  autostartStatusSchema,
  PartialChangeError,
  type AgentsHealth,
  type AutostartStatus,
  type HelloGateAction,
} from "@/api/agents";
import { HELLO_GATE_PURPOSE } from "@/security/helloGate";
import { setPresenceSigner } from "@/security/presenceSigner";
import { expectedText, helloSigner, preparedFor, PROOF, type SignCall } from "@/test/helloGate";
import { ApiError } from "@/api/client";
import {
  agentsHandlers,
  AGENTS_BASE,
  autostartBody,
  healthBody,
  projectItem,
  projectsBody,
  signedJson,
} from "@/test/agents";
import { useSettings } from "@/settings";
import { server } from "@/test/server";
import { NowContext } from "@/widgets/clock";
import {
  AUTOSTART_HELLO_REFUSED_TEXT,
  AUTOSTART_OFF_COLLECTOR_DOWN_TEXT,
  autostartLine,
  autostartProblem,
  enterpriseText,
  storeSize,
  WIPE_HELLO_REFUSED_TEXT,
  wipeProblem,
} from "./AgentsData";
import { SettingsView } from "./SettingsView";
import { mockApi, renderApp, resetStores } from "./test-utils";

type AgentsHealthDetail = AgentsHealth["collector_detail"];

/* 5.2 AS: the wipe and turning the logon switch off ask Windows Hello first (a stand-in signer here). */
let prepares: HelloGateAction[] = [];
let signCalls: SignCall[] = [];

function useHello(outcome: Parameters<typeof helloSigner>[0] = "ok") {
  const { signer, calls } = helloSigner(outcome);
  setPresenceSigner(signer);
  signCalls = calls;
}

/** The prepare goes through the signed settings route; anything else there falls through to the test's own handler. */
function prepareRoute(answer?: (request: Request) => Promise<Response> | Response) {
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      const body = (await request.clone().json()) as { hello_prepare?: HelloGateAction };
      if (body.hello_prepare === undefined) return undefined;
      prepares.push(body.hello_prepare);
      return answer === undefined ? signedJson(request, preparedFor(body.hello_prepare)) : answer(request);
    }),
  );
}

const withHello = (salt: boolean) => `{"include_salt":${String(salt)},"hello":${JSON.stringify(PROOF)}}`;

beforeEach(() => {
  resetStores();
  mockApi();
  prepares = [];
  useHello("ok");
  prepareRoute();
});

afterEach(() => {
  setPresenceSigner(null);
});

const card = () =>
  screen.getByRole("heading", { name: "Agents data", hidden: true }).closest("section") ?? document.body;

/** Answers the wipe with `answer` and records each body it was sent. */
function wipeRoute(answer: (request: Request) => Promise<Response> | Response): string[] {
  const bodies: string[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/wipe`, async ({ request }) => {
      bodies.push(await request.clone().text());
      return answer(request);
    }),
  );
  return bodies;
}

const ok = (salt: boolean) => (request: Request) =>
  signedJson(request, { ok: true, salt_reset: salt, events_before: 1234 });

async function openWipe() {
  const user = userEvent.setup();
  renderApp(<SettingsView tab="agents" />);
  await within(card()).findByText("Running");
  await user.click(within(card()).getByRole("button", { name: "Wipe…" }));
  const dialog = await screen.findByRole("dialog", { name: "Wipe all agents data?" });
  return { user, dialog };
}

describe("Settings → Agents data: status", () => {
  it("shows the collector, the event count, the store size and the cost note", async () => {
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("Running")).toBeInTheDocument();
    expect(within(card()).getByText("1.2K")).toBeInTheDocument();
    expect(within(card()).getByText("2.5 MB")).toBeInTheDocument();
    expect(within(card()).getByText("Costs are estimates from list prices, not bills.")).toBeInTheDocument();
  });

  it.each([
    ["not_running", "Not running"],
    ["unverified", "Unverified"],
  ] as const)("collector %s says %s", async (collector, text) => {
    server.use(...agentsHandlers({ health: healthBody({ collector }) }));
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText(text)).toBeInTheDocument();
  });

  it("an empty store says none yet", async () => {
    server.use(
      ...agentsHandlers({
        health: healthBody({ store: { present: false, events: 0, max_seq: 0, bytes: 0, partial: false } }),
      }),
    );
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("none yet")).toBeInTheDocument();
  });

  it("an unverified health answer is shown as unavailable, not as its claims", async () => {
    server.use(...agentsHandlers({ health: healthBody({ collector: "running" }), tamper: "wrong-proof" }));
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("Unavailable")).toBeInTheDocument();
    expect(within(card()).queryByText("Running")).not.toBeInTheDocument();
  });

  it("formats sizes like Explorer", () => {
    expect(storeSize(0)).toBe("0 B");
    expect(storeSize(1023)).toBe("1023 B");
    expect(storeSize(1024)).toBe("1.0 KB");
    expect(storeSize(5 * 1024 * 1024)).toBe("5.0 MB");
    expect(storeSize(3 * 1024 ** 3)).toBe("3.0 GB");
  });
});

describe("Settings → Agents data: the wipe", () => {
  it("the dialog says what goes and that it can't be undone; the salt option is off by default", async () => {
    const { dialog } = await openWipe();
    expect(dialog).toHaveTextContent(/Every stored agent event, run, status and usage total is deleted/);
    // b9b fix round (open question 4): the wipe also clears the ended launches, and says so
    expect(dialog).toHaveTextContent(
      /the ended launches in the Launched list \(a running launch stays, with its pipeline/,
    );
    expect(card()).toHaveTextContent(/Deletes the stored events, totals and ended launches; can't be undone/);
    expect(dialog).toHaveTextContent(/can't be undone/);
    expect(within(dialog).getByRole("switch", { name: "Also reset the salt" })).not.toBeChecked();
  });

  it("Cancel closes it and sends nothing", async () => {
    const bodies = wipeRoute(ok(false));
    const { user } = await openWipe();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(bodies).toEqual([]);
  });

  it("Escape closes it too and sends nothing", async () => {
    const bodies = wipeRoute(ok(false));
    const { user } = await openWipe();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(bodies).toEqual([]);
  });

  it("confirming wipes without the salt by default and says it is done", async () => {
    const bodies = wipeRoute(ok(false));
    const { user } = await openWipe();
    await user.click(screen.getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(card()).findByText("Agents data wiped.")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(prepares).toEqual(["wipe"]);
    expect(signCalls).toEqual([
      { purpose: HELLO_GATE_PURPOSE, text: await expectedText(preparedFor("wipe")) },
    ]);
    expect(bodies).toEqual([withHello(false)]);
  });

  it("asks Windows Hello in the dialog; a Hello no wipes nothing, says so and can be tried again", async () => {
    useHello("cancelled");
    const bodies = wipeRoute(ok(false));
    const { user, dialog } = await openWipe();
    expect(dialog).toHaveTextContent("Windows Hello asks you to confirm this.");
    await user.click(within(dialog).getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(WIPE_HELLO_REFUSED_TEXT);
    expect(bodies).toEqual([]);
    expect(within(dialog).getByRole("button", { name: "Wipe with Windows Hello" })).toBeEnabled();
  });

  it("a Hello that is not set up, or a refused answer, says so and wipes nothing", async () => {
    useHello("not_enrolled");
    const bodies = wipeRoute((request) =>
      signedJson(request, { detail: { error: "proof refused", message: "x" } }, 403),
    );
    const { user, dialog } = await openWipe();
    await user.click(within(dialog).getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/Windows Hello is not available here/);
    expect(bodies).toEqual([]);
    useHello("ok");
    await user.click(within(dialog).getByRole("button", { name: "Wipe with Windows Hello" }));
    await waitFor(() => {
      expect(within(dialog).getByRole("alert")).toHaveTextContent("Windows Hello's answer was not accepted.");
    });
    expect(within(card()).queryByText(/Agents data wiped/)).not.toBeInTheDocument();
  });

  it("no Hello key enrolled yet: the prepare says so and Hello is never asked", async () => {
    prepareRoute((request) =>
      signedJson(request, { detail: { error: "presence unavailable", message: "x" } }, 503),
    );
    const bodies = wipeRoute(ok(false));
    const { user, dialog } = await openWipe();
    await user.click(within(dialog).getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/enrol the Hello key/);
    expect(signCalls).toEqual([]);
    expect(bodies).toEqual([]);
  });

  it("with the salt option it asks for the salt reset and says so", async () => {
    const bodies = wipeRoute(ok(true));
    const { user, dialog } = await openWipe();
    await user.click(within(dialog).getByRole("switch", { name: "Also reset the salt" }));
    await user.click(screen.getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(card()).findByText("Agents data wiped and the salt reset.")).toBeInTheDocument();
    expect(prepares).toEqual(["wipe_salt"]); // the salt reset is its own approval
    expect(bodies).toEqual([withHello(true)]);
  });

  it("the status is read again after a wipe", async () => {
    let asked = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => {
        asked += 1;
        return signedJson(request, healthBody());
      }),
    );
    wipeRoute(ok(false));
    const { user } = await openWipe();
    const before = asked;
    await user.click(screen.getByRole("button", { name: "Wipe with Windows Hello" }));
    await waitFor(() => {
      expect(asked).toBeGreaterThan(before);
    });
  });

  it.each([
    [
      "the collector is down",
      (request: Request) =>
        signedJson(
          request,
          { detail: { error: "collector down", message: "the collector is not running" } },
          503,
        ),
      /collector is not running, so nothing was wiped/,
    ],
    [
      "the collector's answer was not verified",
      (request: Request) =>
        signedJson(request, { detail: { error: "collector unverified", message: "x" } }, 502),
      /could not be verified/,
    ],
    [
      "the backend's answer has no proof",
      () => HttpResponse.json({ ok: true, salt_reset: false, events_before: 1 }),
      /could not be verified/,
    ],
    [
      "the backend fails",
      (request: Request) => signedJson(request, { detail: { error: "boom", message: "x" } }, 500),
      /The wipe failed/,
    ],
  ])("when %s it says so in the dialog, which stays open", async (_name, answer, text) => {
    wipeRoute(answer);
    const { user, dialog } = await openWipe();
    await user.click(screen.getByRole("button", { name: "Wipe with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(within(card()).queryByText(/Agents data wiped/)).not.toBeInTheDocument();
    // and it can be tried again
    expect(screen.getByRole("button", { name: "Wipe with Windows Hello" })).toBeEnabled();
  });

  it("maps every failure to a fixed sentence (nothing from the answer is shown raw)", () => {
    expect(wipeProblem(new ApiError(0, "x", "timeout"))).toMatch(/did not answer in time/);
    expect(wipeProblem(new ApiError(0, "x", "no signer"))).toMatch(/app secret/);
    expect(wipeProblem(new ApiError(503, "secret path C:\\Users", "weird"))).toBe(
      "The wipe failed. Nothing was changed here.",
    );
    expect(wipeProblem(new Error("x"))).toBe("The wipe failed. Nothing was changed here.");
  });

  it("a refused salt carry reads the collector's own sentence, not the generic one (5.2 DF-A)", () => {
    expect(wipeProblem(new ApiError(409, "raw answer text", "carry failed"))).toBe(
      "The salt reset was refused: the loop history could not be carried over. Nothing was changed.",
    );
  });
});

/* --- A3b: titles and project names ------------------------------------------------------------------------------------ */

function settingsRoute(
  answer: unknown = { ok: true, titles: true, labels: 1, purged: 0 },
  status = 200,
): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      bodies.push(await request.clone().json());
      return signedJson(request, answer, status);
    }),
  );
  return bodies;
}

const HASH_A = "h:a1b2c3d4e5f60001";
const HASH_B = "h:9f8e7d6c5b4a3921";
const PROJECTS = [
  projectItem({ project_hash: HASH_A, label: "Orion", name: "Orion", runs: 3 }),
  projectItem({ project_hash: HASH_B, label: null, name: "#9f8e7d", runs: 1 }),
];

describe("Settings → Agents data: titles", () => {
  it("is off by default; turning it on asks nothing and posts titles: true", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", { name: "Session titles" });
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    await waitFor(() => {
      expect(bodies).toEqual([{ titles: true }]);
    });
    expect(await within(card()).findByRole("status")).toHaveTextContent("Titles are on.");
  });

  it("an unreadable settings file says how to start over, in fixed text", async () => {
    settingsRoute(
      { detail: { message: "the agents settings file could not be read", error: "settings unreadable" } },
      503,
    );
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", { name: "Session titles" });
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    await user.click(toggle);
    const alert = await within(card()).findByRole("alert");
    expect(alert).toHaveTextContent("could not be read");
    expect(alert).toHaveTextContent("delete agents-settings.json");
    expect(alert).not.toHaveTextContent("the agents settings file could not be read"); // never the answer's own text
  });

  it("turning it off asks first, then posts titles: false and says how many were cleared", async () => {
    server.use(...agentsHandlers({ projects: projectsBody(PROJECTS, { titles: true }) }));
    const bodies = settingsRoute({ ok: true, titles: false, labels: 1, purged: 7 });
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", { name: "Session titles" });
    await waitFor(() => {
      expect(toggle).toBeChecked();
    });
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Turn titles off?" });
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(bodies).toEqual([]);
    await user.click(toggle);
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Turn off and delete titles" }),
    );
    await waitFor(() => {
      expect(bodies).toEqual([{ titles: false }]);
    });
    expect(await within(card()).findByText(/7 stored entries cleared/)).toBeInTheDocument();
  });

  it("a collector that is down is a fixed sentence", async () => {
    settingsRoute({ detail: { message: "x", error: "collector down" } }, 503);
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", { name: "Session titles" });
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    await user.click(toggle);
    expect(await within(card()).findByRole("alert")).toHaveTextContent("not running");
  });
});

/* --- CS (stage 5.1): side sessions in Your turn ---------------------------------------------------------------------- */

describe("Settings → Agents data: side sessions in Your turn", () => {
  const SWITCH = { name: "Show side sessions in Your turn" };

  it("is off by default, with a plain help line; turning it on saves side_sessions: true", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", SWITCH);
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(
      "Sessions another Claude session started report back to it, so they stay out of Your turn unless that session had already closed. Approvals and failures still show.",
    );
    await user.click(toggle);
    await waitFor(() => {
      expect(bodies).toEqual([{ side_sessions: true }]);
    });
    expect(await within(card()).findByRole("status")).toHaveTextContent(
      "Side sessions are listed in Your turn.",
    );
  });

  it("shows the saved state and turning it off saves side_sessions: false, asking nothing", async () => {
    server.use(...agentsHandlers({ projects: projectsBody(PROJECTS, { side_sessions: true }) }));
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", SWITCH);
    await waitFor(() => {
      expect(toggle).toBeChecked();
    });
    await user.click(toggle);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(bodies).toEqual([{ side_sessions: false }]);
    });
    expect(await within(card()).findByRole("status")).toHaveTextContent(
      "Side sessions are left out of Your turn.",
    );
  });

  it("an older server that sends no switch reads as off", async () => {
    const older: Partial<ReturnType<typeof projectsBody>> = projectsBody(PROJECTS);
    delete older.side_sessions;
    server.use(...agentsHandlers({ projects: older as ReturnType<typeof projectsBody> }));
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", SWITCH);
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    expect(toggle).not.toBeChecked();
  });

  it.each(["semi", "full"] as const)("works at privacy %s (a boolean: nothing to mask)", async (level) => {
    useSettings.setState({ privacy: level });
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", SWITCH);
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    await user.click(toggle);
    await waitFor(() => {
      expect(bodies).toEqual([{ side_sessions: true }]);
    });
  });

  it("a collector that is down is a fixed sentence and the switch is not changed", async () => {
    settingsRoute({ detail: { message: "x", error: "collector down" } }, 503);
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", SWITCH);
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    await user.click(toggle);
    expect(await within(card()).findByRole("alert")).toHaveTextContent("not running");
    expect(toggle).not.toBeChecked();
  });
});

describe("Settings → Agents data: projects", () => {
  it("lists the projects with their runs, renames one and clears another's name", async () => {
    server.use(...agentsHandlers({ projects: projectsBody(PROJECTS) }));
    const bodies = settingsRoute();
    const user = userEvent.setup();
    // A3c: the clock is pinned a day after the fixtures' last activity (a project idle for 14 days folds away)
    renderApp(
      <NowContext.Provider value={Date.parse("2026-11-17T12:00:00Z")}>
        <SettingsView tab="agents" />
      </NowContext.Provider>,
    );
    const list = await within(card()).findByRole("list", { name: "Projects" });
    expect(within(list).getByText("Orion")).toBeInTheDocument();
    expect(within(list).getByText("#9f8e7d")).toBeInTheDocument();
    expect(within(list).getByText(/3 runs/)).toBeInTheDocument();
    expect(within(list).getByText(/· 1 run ·/)).toBeInTheDocument();
    // an unnamed project has nothing to clear
    expect(within(list).getAllByRole("button", { name: /^Clear/ })).toHaveLength(1);
    await user.click(within(list).getByRole("button", { name: "Rename #9f8e7d" }));
    const box = await within(list).findByRole("form", { name: "Rename project" });
    await user.type(within(box).getByRole("textbox", { name: "Project name" }), "Lyra");
    await user.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ project_hash: HASH_B, label: "Lyra" }]);
    });
    await waitFor(() => {
      expect(within(list).queryByRole("form", { name: "Rename project" })).not.toBeInTheDocument();
    });
    expect(within(list).getByRole("button", { name: /^Rename (Lyra|#9f8e7d)$/ })).toHaveFocus(); // back to its row
    await user.click(within(list).getByRole("button", { name: "Clear the name Orion" }));
    await waitFor(() => {
      expect(bodies).toEqual([
        { project_hash: HASH_B, label: "Lyra" },
        { project_hash: HASH_A, label: null },
      ]);
    });
  });

  it.each(["semi", "full"] as const)("at privacy %s the names are hidden, never listed", async (privacy) => {
    server.use(...agentsHandlers({ projects: projectsBody(PROJECTS) })); // even if an answer listed them
    useSettings.setState({ privacy });
    renderApp(<SettingsView tab="agents" />);
    expect(
      await within(card()).findByText("Turn privacy off to see and edit project names."),
    ).toBeInTheDocument();
    expect(within(card()).queryByRole("list", { name: "Projects" })).not.toBeInTheDocument();
    expect(within(card()).queryByText("Orion")).not.toBeInTheDocument();
  });

  it("a masked answer is hidden too, and an empty one says so", async () => {
    server.use(...agentsHandlers({ projects: projectsBody([], { masked: true }) }));
    renderApp(<SettingsView tab="agents" />);
    expect(
      await within(card()).findByText("Turn privacy off to see and edit project names."),
    ).toBeInTheDocument();
  });

  it("with no projects yet it says so", async () => {
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("No projects yet.")).toBeInTheDocument();
  });

  it("says when only the most recent are listed", async () => {
    server.use(...agentsHandlers({ projects: projectsBody(PROJECTS, { total: 640 }) }));
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("The 2 most recent of 640.")).toBeInTheDocument();
  });
});

/* --- A7: start the collector at logon ------------------------------------------------------------------------------ */

/** The switch's POST: records each action; `answer` gets the action and returns the signed reply. */
function autostartRoute(
  answer: (action: string, request: Request) => Promise<Response> | Response,
): string[] {
  const actions: string[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/autostart`, async ({ request }) => {
      const body = (await request.clone().json()) as { action: string };
      actions.push(body.action);
      return answer(body.action, request);
    }),
  );
  return actions;
}

const done = (note: string, status: Partial<AutostartStatus>) => (action: string, request: Request) =>
  signedJson(request, { ok: true, action, changed: true, note, status: autostartBody(status) });

const failed =
  (error: string, status = 502) =>
  (_action: string, request: Request) =>
    signedJson(request, { detail: { message: "x", error } }, status);

async function openSwitch(status: Partial<AutostartStatus> = {}) {
  server.use(...agentsHandlers({ autostart: autostartBody(status) }));
  const user = userEvent.setup();
  renderApp(<SettingsView tab="agents" />);
  const toggle = await within(card()).findByRole("switch", { name: "Start the collector at logon" });
  await waitFor(() => {
    expect(within(card()).queryByText("Checking the logon task…")).not.toBeInTheDocument();
  });
  return { user, toggle };
}

describe("Settings → Agents data: start the collector at logon", () => {
  it("is off by default and says what it does", async () => {
    const { toggle } = await openSwitch();
    expect(toggle).not.toBeChecked();
    expect(toggle).toBeEnabled();
    expect(toggle).toHaveAccessibleDescription("Runs in the background at logon; uses under 1 % CPU");
    expect(within(card()).getByText("Off.")).toBeInTheDocument();
    expect(within(card()).queryByRole("button", { name: "Start it now" })).not.toBeInTheDocument();
    expect(within(card()).queryByRole("button", { name: "Repair" })).not.toBeInTheDocument();
  });

  it("turning it on asks first; Cancel sends nothing and leaves it off", async () => {
    const actions = autostartRoute(done("on", { state: "on", registered: true, current: true }));
    const { user, toggle } = await openSwitch();
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Start the collector at logon?" });
    expect(dialog).toHaveTextContent(/for your Windows account only \(no admin rights\)/);
    expect(dialog).toHaveTextContent(/turn it off here at any time/);
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(actions).toEqual([]);
    expect(toggle).not.toBeChecked();
  });

  it("confirming turns it on, signed, and shows the new state", async () => {
    const actions = autostartRoute(done("on", { state: "on", registered: true, current: true }));
    const { user, toggle } = await openSwitch();
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Start the collector at logon?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn on" }));
    expect(await within(card()).findByRole("status")).toHaveTextContent(
      "On. The collector starts at your next logon.",
    );
    expect(actions).toEqual(["enable"]);
    expect(toggle).toBeChecked();
    expect(within(card()).getByText("On: the collector starts at each logon.")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("when on and the collector is not running it offers Start it now", async () => {
    const actions = autostartRoute(
      done("started", { state: "on", registered: true, current: true, collector: "running" }),
    );
    const { user } = await openSwitch({
      state: "on",
      registered: true,
      current: true,
      collector: "not_running",
    });
    expect(
      within(card()).getByText("On: the collector starts at each logon. It is not running now."),
    ).toBeVisible();
    await user.click(within(card()).getByRole("button", { name: "Start it now" }));
    expect(await within(card()).findByRole("status")).toHaveTextContent("The collector is running.");
    expect(actions).toEqual(["start"]);
    expect(within(card()).queryByRole("button", { name: "Start it now" })).not.toBeInTheDocument();
  });

  it("turning it off asks first and says the collector stopped", async () => {
    const actions = autostartRoute(done("stopped", { collector: "not_running" }));
    const { user, toggle } = await openSwitch({ state: "on", registered: true, current: true });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Stop starting the collector at logon?" });
    expect(dialog).toHaveTextContent(/the running collector is stopped/);
    await user.click(within(dialog).getByRole("button", { name: "Turn off with Windows Hello" }));
    expect(await within(card()).findByRole("status")).toHaveTextContent(
      "Off. The logon task was removed and the collector stopped.",
    );
    expect(actions).toEqual(["disable"]);
    expect(prepares).toEqual(["autostart_off"]);
    expect(signCalls).toEqual([
      { purpose: HELLO_GATE_PURPOSE, text: await expectedText(preparedFor("autostart_off")) },
    ]);
    expect(toggle).not.toBeChecked();
  });

  it("turning it off sends the Hello answer; turning it on asks no Hello", async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/autostart`, async ({ request }) => {
        const body = (await request.clone().json()) as { action: string };
        bodies.push(body);
        return done(body.action === "enable" ? "on" : "stopped", {
          state: body.action === "enable" ? "on" : "off",
          registered: body.action === "enable",
          current: body.action === "enable" ? true : null,
        })(body.action, request);
      }),
    );
    const { user, toggle } = await openSwitch();
    await user.click(toggle);
    await user.click(
      within(await screen.findByRole("dialog", { name: "Start the collector at logon?" })).getByRole(
        "button",
        {
          name: "Turn on",
        },
      ),
    );
    await waitFor(() => {
      expect(toggle).toBeChecked();
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(document.body.style.pointerEvents).not.toBe("none");
    });
    expect(prepares).toEqual([]);
    expect(signCalls).toEqual([]);
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Stop starting the collector at logon?" });
    expect(dialog).toHaveTextContent("Windows Hello asks you to confirm this.");
    await user.click(within(dialog).getByRole("button", { name: "Turn off with Windows Hello" }));
    await waitFor(() => {
      expect(toggle).not.toBeChecked();
    });
    expect(bodies).toEqual([{ action: "enable" }, { action: "disable", hello: PROOF }]);
  });

  it("a Hello no leaves it on and says so; nothing is sent", async () => {
    useHello("cancelled");
    const actions = autostartRoute(done("stopped", { collector: "not_running" }));
    const { user, toggle } = await openSwitch({ state: "on", registered: true, current: true });
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Stop starting the collector at logon?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn off with Windows Hello" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(AUTOSTART_HELLO_REFUSED_TEXT);
    expect(actions).toEqual([]);
    expect(toggle).toBeChecked();
  });

  it("with the collector down, Hello can't confirm turning it off: it says to start it first", async () => {
    prepareRoute((request) =>
      signedJson(request, { detail: { error: "collector down", message: "x" } }, 503),
    );
    const actions = autostartRoute(done("stopped", { collector: "not_running" }));
    const { user, toggle } = await openSwitch({
      state: "on",
      registered: true,
      current: true,
      collector: "not_running",
    });
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Stop starting the collector at logon?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn off with Windows Hello" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(AUTOSTART_OFF_COLLECTOR_DOWN_TEXT);
    // the real task name has a per-checkout suffix: the words say what it starts with
    expect(AUTOSTART_OFF_COLLECTOR_DOWN_TEXT).toContain(
      "the task whose name starts with MissionControl-AgentsCollector-",
    );
    expect(actions).toEqual([]);
    expect(signCalls).toEqual([]);
    expect(toggle).toBeChecked();
  });

  it("an out-of-date task says why and Repair fixes it", async () => {
    const actions = autostartRoute(done("repaired", { state: "on", registered: true, current: true }));
    const { user, toggle } = await openSwitch({
      state: "stale",
      registered: true,
      current: false,
      problems: ["interpreter changed", "module missing"],
    });
    expect(toggle).toBeChecked();
    expect(
      within(card()).getByText(
        "The logon task is out of date: it uses a different Python, the app's folder has moved.",
      ),
    ).toBeInTheDocument();
    await user.click(within(card()).getByRole("button", { name: "Repair" }));
    expect(await within(card()).findByRole("status")).toHaveTextContent("Repaired.");
    expect(actions).toEqual(["repair"]);
    expect(within(card()).queryByRole("button", { name: "Repair" })).not.toBeInTheDocument();
  });

  it.each([
    [1, "An older copy of the app left a logon task that can no longer run."],
    [2, "2 older copies of the app left a logon task that can no longer run."],
  ])("%i dead task(s) from another copy offer Repair while off", async (n, text) => {
    const { toggle } = await openSwitch({ others: 3, others_stale: n });
    expect(toggle).not.toBeChecked();
    expect(within(card()).getByText(text)).toBeInTheDocument();
    expect(within(card()).getByRole("button", { name: "Repair" })).toBeEnabled();
  });

  it("a task with our name that is not ours locks the switch and offers no repair", async () => {
    const { toggle } = await openSwitch({
      state: "stale",
      registered: true,
      current: false,
      problems: ["task not ours"],
    });
    expect(toggle).toBeDisabled();
    expect(within(card()).getByText(/it was not made by the dashboard/)).toBeInTheDocument();
    expect(within(card()).queryByRole("button", { name: "Repair" })).not.toBeInTheDocument();
  });

  it("an unreadable Task Scheduler locks the switch and says so", async () => {
    const { toggle } = await openSwitch({ state: "error", registered: null, error: "access denied" });
    expect(toggle).toBeDisabled();
    expect(
      within(card()).getByText("The Task Scheduler could not be read, so the state is unknown."),
    ).toBeInTheDocument();
  });

  it("a refused change says so, changes nothing here and reads the state again", async () => {
    let reads = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/autostart`, ({ request }) => {
        reads += 1;
        return signedJson(request, { ok: true, ...autostartBody() });
      }),
    );
    autostartRoute(failed("autostart denied"));
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    const toggle = await within(card()).findByRole("switch", { name: "Start the collector at logon" });
    await waitFor(() => {
      expect(toggle).toBeEnabled();
    });
    await user.click(toggle);
    await user.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(
      "Windows refused the change (access denied). Nothing was changed.",
    );
    expect(toggle).not.toBeChecked();
    await waitFor(() => {
      expect(reads).toBe(2);
    });
  });

  it("an answer that fails its proof is not trusted", async () => {
    autostartRoute((action, request) =>
      signedJson(
        request,
        { ok: true, action, changed: true, note: "on", status: autostartBody() },
        200,
        "wrong-proof",
      ),
    );
    const { user, toggle } = await openSwitch();
    await user.click(toggle);
    await user.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(
      "The answer could not be verified, so the change may not have happened.",
    );
  });

  it("a worktree says its task would run that copy's code", async () => {
    await openSwitch({ in_worktree: true });
    expect(within(card()).getByText(/This is a development copy \(a git worktree\)/)).toBeInTheDocument();
  });

  it("a switch the backend does not offer says it is not available", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/autostart`, ({ request }) =>
        signedJson(request, { detail: { message: "x", error: "autostart unavailable" } }, 503),
      ),
    );
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("The switch is not available here.")).toBeInTheDocument();
    expect(within(card()).getByRole("switch", { name: "Start the collector at logon" })).toBeDisabled();
  });

  it("maps every refusal to a fixed sentence", () => {
    const cases: [string | null, RegExp][] = [
      ["autostart denied", /access denied/],
      ["autostart not ours", /not made by the dashboard/],
      ["autostart off", /Turn the switch on first/],
      ["autostart stale", /Repair it first/],
      ["autostart mismatch", /removed again\. Nothing was changed/],
      ["autostart unavailable", /not available here/],
      ["collector unverified", /could not be verified/],
      ["unverified answer", /could not be verified/],
      ["no signer", /needs the app secret/],
      ["agents unavailable", /needs the app secret/],
      ["timeout", /did not answer in time/],
      ["autostart failed", /could not be reached/],
      [null, /could not be reached/],
    ];
    for (const [code, text] of cases) expect(autostartProblem(new ApiError(502, "x", code))).toMatch(text);
    expect(autostartProblem(new Error("x"))).toMatch(/could not be reached/);
  });

  it("every problem label has its own plain text", () => {
    const texts = new Set<string>();
    for (const problem of AUTOSTART_PROBLEMS) {
      const line = autostartLine(autostartBody({ state: "stale", registered: true, problems: [problem] }));
      expect(line.problem).toBe(true);
      expect(line.text).toMatch(/^The logon task is out of date: [a-z].+\.$/);
      texts.add(line.text);
    }
    expect(texts.size).toBe(AUTOSTART_PROBLEMS.length);
    expect(autostartLine(autostartBody({ state: "on", registered: true, current: true })).problem).toBe(
      false,
    );
  });

  it("an old 10-minute watchdog is read by its own label and says Repair fixes it (5.2 FX2, the SF3 follow-up)", () => {
    const served = {
      ...autostartBody({ state: "stale", registered: true }),
      problems: ["watchdog interval old"],
    };
    const status = autostartStatusSchema.parse(served);
    expect(autostartLine(status).text).toBe(
      "The logon task is out of date: it uses the older 10-minute restart check (Repair updates it).",
    );
  });

  it.each([
    ["already on", "On. The collector starts at your next logon.", "status"],
    ["off", "Off. The logon task was removed.", "status"],
    ["already off", "Off.", "status"],
    ["stop not confirmed", "did not confirm it stopped", "alert"],
    ["unverified collector left running", "could not be verified, so it was left alone", "alert"],
    ["nothing to repair", "Nothing needed repair.", "status"],
    ["start requested", "Start requested; the collector has not answered yet.", "alert"],
    ["already running", "The collector is already running.", "status"],
    ["on, unverified", "does not read back as expected. Try Repair.", "alert"],
    ["something new", "Done.", "status"],
  ] as const)("the note %s reads %s", async (note, text, role) => {
    autostartRoute(done(note, { state: "on", registered: true, current: true, collector: "not_running" }));
    const { user } = await openSwitch({
      state: "on",
      registered: true,
      current: true,
      collector: "not_running",
    });
    await user.click(within(card()).getByRole("button", { name: "Start it now" }));
    expect(await within(card()).findByRole(role)).toHaveTextContent(text);
  });

  it("a partly done turn-off says the collector stopped but the task stayed", async () => {
    const actions = autostartRoute((_action, request) =>
      signedJson(
        request,
        {
          detail: {
            message: "Part of the change was made; check the status.",
            error: "autostart denied",
            changed: true,
          },
        },
        502,
      ),
    );
    const { user, toggle } = await openSwitch({ state: "on", registered: true, current: true });
    await user.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "Stop starting the collector at logon?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn off with Windows Hello" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(
      "The collector was stopped, but the logon task could not be removed: Windows refused (access denied).",
    );
    expect(actions).toEqual(["disable"]);
  });

  it("maps a partly done change by action and reason", () => {
    const partial = (code: string | null) => new PartialChangeError(502, "x", code);
    expect(autostartProblem(partial("autostart failed"), "repair")).toBe(
      "Some of the repair was done, but not all of it: the Task Scheduler failed.",
    );
    expect(autostartProblem(partial("autostart mismatch"), "enable")).toMatch(
      /^A logon task was registered but could not be removed again; turn the switch off to remove it: the task did not read back as expected\.$/,
    );
    expect(autostartProblem(partial(null), "start")).toBe(
      "The collector was started, but not confirmed: the Task Scheduler failed.",
    );
    expect(autostartProblem(partial("autostart denied"))).toMatch(/access denied\)\. Nothing was changed/); // no action
  });

  it("a collector that cannot be checked gets its own text and no Start it now", async () => {
    await openSwitch({ state: "on", registered: true, current: true, collector: "unverified" });
    expect(
      within(card()).getByText(
        "On: the collector starts at each logon. Whether it is running now could not be checked.",
      ),
    ).toBeVisible();
    expect(within(card()).queryByRole("button", { name: "Start it now" })).not.toBeInTheDocument();
  });

  it("Start it now follows this checkout's own current task, not the overall state", async () => {
    // current, but dead tasks from a moved copy make the overall state "stale": starting this copy still works
    await openSwitch({
      state: "stale",
      registered: true,
      current: true,
      collector: "not_running",
      others: 1,
      others_stale: 1,
    });
    expect(within(card()).getByRole("button", { name: "Start it now" })).toBeVisible();
    expect(within(card()).getByRole("button", { name: "Repair" })).toBeVisible();
  });

  it("a stale task of this checkout offers Repair but not Start it now", async () => {
    await openSwitch({
      state: "stale",
      registered: true,
      current: false,
      collector: "not_running",
      problems: ["disabled"],
    });
    expect(within(card()).getByText(/disabled in the Task Scheduler/)).toBeVisible();
    expect(within(card()).queryByRole("button", { name: "Start it now" })).not.toBeInTheDocument();
    expect(within(card()).getByRole("button", { name: "Repair" })).toBeVisible();
  });

  it("an answer without a status reads the state again", async () => {
    let reads = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/autostart`, ({ request }) => {
        reads += 1;
        return signedJson(request, {
          ok: true,
          ...autostartBody({ state: "on", registered: true, current: true, collector: "not_running" }),
        });
      }),
    );
    autostartRoute((action, request) =>
      signedJson(request, { ok: true, action, changed: true, note: "started", status: null }),
    );
    const user = userEvent.setup();
    renderApp(<SettingsView tab="agents" />);
    await user.click(await within(card()).findByRole("button", { name: "Start it now" }));
    expect(await within(card()).findByRole("status")).toHaveTextContent("The collector is running.");
    await waitFor(() => {
      expect(reads).toBe(2);
    });
  });
});

const detail = (instances?: NonNullable<AgentsHealthDetail>["instances"]): AgentsHealthDetail => ({
  uptime_s: 1,
  store_events: 1,
  store_runs: 1,
  live: {},
  ...(instances === undefined ? {} : { instances }),
});

describe("Settings → Agents data: the enterprise install (A3d)", () => {
  it("says how many agent-mode sessions are watched", async () => {
    server.use(
      ...agentsHandlers({
        health: healthBody({
          collector_detail: detail({ "claude-code-3p": { state: "watching", sessions: 3, skipped: 0 } }),
        }),
      }),
    );
    renderApp(<SettingsView tab="agents" />);
    expect(await within(card()).findByText("Watching 3 sessions")).toBeInTheDocument();
    expect(within(card()).getByText("Claude (enterprise)")).toBeInTheDocument();
  });

  it("says unknown while the collector does not report it", async () => {
    renderApp(<SettingsView tab="agents" />);
    await within(card()).findByText("Running");
    expect(within(card()).getByText("Unknown")).toBeInTheDocument();
  });

  it.each([
    [undefined, "muted", "Unknown"],
    [{ state: "absent", sessions: 0, skipped: 0 }, "muted", "Not found"],
    [{ state: "off", sessions: 0, skipped: 0 }, "muted", "Off"],
    [{ state: "watching", sessions: 1, skipped: 0 }, "ok", "Watching 1 session"],
    [{ state: "watching", sessions: 0, skipped: 0 }, "ok", "Watching 0 sessions"],
    [{ state: "watching", sessions: null, skipped: null }, "ok", "Watching 0 sessions"],
    [{ state: "watching", sessions: 256, skipped: 12 }, "ok", "Watching 256 sessions (12 older skipped)"],
  ] as const)("%o is %s: %s", (entry, tone, text) => {
    const health = healthBody({
      collector_detail: detail(entry === undefined ? {} : { "claude-code-3p": { ...entry } }),
    });
    expect(enterpriseText(health)).toEqual({ tone, text });
  });

  it("no answer, or no detail, is unknown", () => {
    expect(enterpriseText(null)).toEqual({ tone: "muted", text: "Unknown" });
    expect(enterpriseText(healthBody())).toEqual({ tone: "muted", text: "Unknown" });
  });
});
