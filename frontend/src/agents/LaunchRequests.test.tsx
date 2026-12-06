import { createHash } from "node:crypto";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { launchesSchema } from "@/api/agents";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { useSettings } from "@/settings";
import { LaunchSettings, REQUESTS_OFF_UNLOCKED_TEXT, REQUESTS_UNAPPROVED_TEXT } from "@/shell/LaunchSettings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  CLAIMED_SESSION,
  LAUNCH_ID,
  launchesBody,
  launchRequest,
  liveBody,
  REQUEST_ID,
  run,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "./AgentsPage";
import { findRun, NO_SESSION_TEXT, REQUESTS_NOTE, UNKNOWN_SESSION_TEXT } from "./LaunchRequests";
import { AGENT_REQUEST_TEXT, summaryCallouts, summarySections } from "./summarySections";

/* B8c: the Agents page's Launch requests group, its Review (the normal Hello step) and Dismiss, the summary's request
 * section, and Settings → Launch's switch. MSW answers signed, as the server does. */

const CLAIMED_RUN = "0a1b2c3d-0000-5000-8000-000000000099"; // the board's run id of the claimed session
const OTHER_ID = "5e6f7a8b-0000-4000-8000-00000000000d";
const SUMMARY = [
  "Requested by an agent: made 2026-11-16T11:55:00.000Z; the brief may have been written by an agent",
  `Request: ${REQUEST_ID}`,
  `Claimed session: ${CLAIMED_SESSION}`,
  "Brief blob: 89abcdef0123; last changed in 0123456789ab at 2026-11-19T09:00:00+00:00",
  "Brief (first lines):",
  "  | # Demo brief: do: the thing",
  "Template: implementer (Implement a brief) version 1234567890ab",
  "Model: opus",
].join("\n");

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

function route(path: string, answer: (request: Request) => Promise<Response> | Response): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/${path}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()));
      return answer(request);
    }),
  );
  return bodies;
}

const prepared = (request: Request) =>
  signedJson(request, {
    ok: true,
    launch_id: LAUNCH_ID,
    nonce: "f".repeat(32),
    summary: SUMMARY,
    summary_sha256: "e".repeat(64),
    expires_in_s: 300,
    may_run_commands: false,
    presence: true,
  });

beforeEach(() => {
  resetStores();
  mockApi();
});

afterEach(() => {
  setPresenceSigner(null);
});

const page = () => renderApp(<AgentsPage />);
// (second review M2) the group is a section of the agents-attention widget, which the page shows as its Needs you panel
const group = async () => {
  const list = await screen.findByRole("list", { name: "Open launch requests" });
  const box = list.closest<HTMLElement>("[data-launch-requests]");
  if (box === null) throw new Error("no Launch requests group");
  return box;
};

describe("the Launch requests group", () => {
  it("is hidden while no request is open", async () => {
    server.use(...agentsHandlers({ launches: launchesBody({ requests_on: true }) }));
    page();
    await screen.findByRole("region", { name: "Needs you" });
    expect(screen.queryByRole("list", { name: "Open launch requests" })).toBeNull();
  });

  it("lists each request with its template, brief, slot, repo and how long ago it was asked", async () => {
    server.use(
      ...agentsHandlers({ launches: launchesBody({ requests: [launchRequest()], requests_on: true }) }),
    );
    page();
    const region = await group();
    expect(region).toHaveTextContent(REQUESTS_NOTE);
    const row = within(region).getAllByRole("listitem")[0];
    expect(row).toHaveTextContent("implementer");
    expect(row).toHaveTextContent("docs/briefs/demo-step.md");
    expect(row).toHaveTextContent("slot 4");
    expect(row).toHaveTextContent("Orion");
    expect(row).toHaveTextContent(NO_SESSION_TEXT);
    expect(within(region).queryByRole("button", { name: "Dismiss all" })).toBeNull();
  });

  it("names the claimed session only as a claim, from the board, and an unknown one as unknown", async () => {
    const live = liveBody([run({ run_id: CLAIMED_RUN, title: "Refactor the parser" })]);
    server.use(
      ...agentsHandlers({
        live,
        launches: launchesBody({
          requests: [
            launchRequest({ claimed_session: CLAIMED_SESSION, claimed_run_id: CLAIMED_RUN }),
            launchRequest({ request_id: OTHER_ID, slot: 5, claimed_session: OTHER_ID, claimed_run_id: null }),
          ],
        }),
      }),
    );
    page();
    const region = await group();
    await waitFor(() => {
      expect(region).toHaveTextContent("Claims to be Refactor the parser");
    });
    expect(region).toHaveTextContent(UNKNOWN_SESSION_TEXT);
    expect(within(region).getByRole("button", { name: "Dismiss all" })).toBeInTheDocument();
  });

  it("Review prepares from the request id alone and the dialog leads with the agent's request", async () => {
    const asked = route("launch/prepare", prepared);
    const committed = route("launch/commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    const signed: string[] = [];
    setPresenceSigner(
      signerWith((_purpose, message) => {
        signed.push(new TextDecoder().decode(message));
        return Promise.resolve("c2ln");
      }),
    );
    server.use(
      ...agentsHandlers({
        launches: launchesBody({ requests: [launchRequest({ claimed_session: CLAIMED_SESSION })] }),
      }),
    );
    const user = userEvent.setup();
    page();
    await user.click(
      within(await group()).getByRole("button", { name: "Review the request for implementer" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Approve this launch request?" });
    expect(asked).toEqual([{ request_id: REQUEST_ID, privacy: "off" }]);
    expect(within(dialog).getByText(AGENT_REQUEST_TEXT)).toHaveAttribute("data-callout", "agent-request");
    const sections = dialog.querySelectorAll("[data-summary-section]");
    expect(sections[0]).toHaveAttribute("data-summary-section", "request");
    expect(dialog.querySelector("[data-request-note]")).toHaveTextContent(UNKNOWN_SESSION_TEXT);
    expect(committed).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toHaveLength(1);
    });
    // wi-i R-I-4: through LaunchRequests, Hello signs the summary exactly as prepare sent it (headline shown, all open)
    expect(signed).toEqual([
      `${LAUNCH_ID}\0${"f".repeat(32)}\0${createHash("sha256").update(SUMMARY).digest("hex")}`,
    ]);
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  it("a refused review says why in the row and starts nothing", async () => {
    route("launch/prepare", (request) =>
      signedJson(
        request,
        {
          detail: {
            error: "version mismatch",
            message:
              "The launch repo's HEAD moved since the request (a brief may have changed): dismiss it and ask again.",
          },
        },
        409,
      ),
    );
    server.use(...agentsHandlers({ launches: launchesBody({ requests: [launchRequest()] }) }));
    const user = userEvent.setup();
    page();
    const region = await group();
    await user.click(within(region).getByRole("button", { name: "Review the request for implementer" }));
    expect(await within(region).findByRole("alert")).toHaveTextContent("HEAD moved since the request");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("Dismiss sends the one request id; Dismiss all sends all", async () => {
    const dismissed = route("launch/requests/dismiss", (request) =>
      signedJson(request, { ok: true, dismissed: 1 }),
    );
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          requests: [launchRequest(), launchRequest({ request_id: OTHER_ID, slot: 5 })],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    const region = await group();
    const [first] = within(region).getAllByRole("button", { name: "Dismiss the request for implementer" });
    if (first === undefined) throw new Error("no Dismiss button");
    await user.click(first);
    await user.click(within(region).getByRole("button", { name: "Dismiss all" }));
    await waitFor(() => {
      expect(dismissed).toEqual([{ request_id: REQUEST_ID }, { all: true }]);
    });
  });
});

describe("the request helpers", () => {
  it("drops a malformed request, not the whole launches answer", () => {
    const parsed = launchesSchema.parse({
      ...launchesBody(),
      requests: [launchRequest(), { ...launchRequest(), request_id: "x" }, { ...launchRequest(), slot: 12 }],
    });
    expect(parsed.requests.map((r) => r.request_id)).toEqual([REQUEST_ID]);
    const old = launchesSchema.parse({ ...launchesBody(), requests: undefined, requests_on: undefined });
    expect(old.requests).toEqual([]);
    expect(old.requests_on).toBe(false);
  });

  it("finds a claimed run among the groups, their children and the older runs", () => {
    const child = run({ run_id: "r-child" });
    const live = liveBody([run({ children: [child] })], {}, [run({ run_id: "r-old", stale: true })]);
    expect(findRun(live, "r-child")?.run_id).toBe("r-child");
    expect(findRun(live, "r-old")?.run_id).toBe("r-old");
    expect(findRun(live, "r-none")).toBeNull();
    expect(findRun(null, "r-child")).toBeNull();
    expect(findRun(live, null)).toBeNull();
  });

  it("puts the request's lines in their own first section and the brief's lines as plain text", () => {
    const sections = summarySections(SUMMARY);
    expect(sections[0]?.id).toBe("request");
    expect(sections[0]?.rows.map((r) => r.key)).toEqual([
      "Requested by an agent",
      "Request",
      "Claimed session",
      "Brief blob",
      null,
      null,
    ]);
    expect(sections[0]?.rows[5]).toMatchObject({ key: null, value: "  | # Demo brief: do: the thing" });
    expect(sections[0]?.rows[1]?.mono).toBe(true);
    expect(summaryCallouts(SUMMARY, false)[0]).toEqual({ id: "agent-request", text: AGENT_REQUEST_TEXT });
    expect(summaryCallouts("Template: smoke", false).map((c) => c.id)).not.toContain("agent-request");
    expect(summarySections("Launch requests: off -> on (an agent may ask)")[0]?.id).toBe("change");
  });
});

describe("Settings → Launch: allow launch requests", () => {
  it("turning it on goes through Hello; the switch shows the file's state and says when it isn't approved", async () => {
    const sent = route("launch/settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    const preparedChanges = route("launch/settings/prepare", (request) =>
      signedJson(request, {
        ok: true,
        change_id: LAUNCH_ID,
        nonce: "f".repeat(32),
        summary: `Launch settings change (needs Windows Hello)\nChange: allow launch requests\nSettings digest: ${"a".repeat(64)}`,
        doc_sha256: "a".repeat(64),
        expires_in_s: 300,
        presence: true,
      }),
    );
    useSettings.setState({ privacy: "off" });
    server.use(...agentsHandlers({ launches: launchesBody() }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const toggle = await screen.findByRole("switch", { name: "Allow launch requests" });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    await screen.findByRole("dialog");
    expect(sent).toEqual([{ requests: true }]);
    expect(preparedChanges).toEqual([{ change: { requests: true }, privacy: "off" }]);
  });

  it("says so when the file has requests on but the approval doesn't", async () => {
    server.use(
      ...agentsHandlers({ launches: launchesBody({ requests_on: false, settings: { requests: true } }) }),
    );
    renderApp(<LaunchSettings />);
    expect(await screen.findByRole("switch", { name: "Allow launch requests" })).toBeChecked();
    expect(screen.getByText(REQUESTS_UNAPPROVED_TEXT)).toBeInTheDocument();
    expect(screen.queryByText(REQUESTS_OFF_UNLOCKED_TEXT)).toBeNull();
  });

  it("says an off isn't locked while the last Hello approval still allows requests (second review L5)", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({ settings: { requests: false, requests_in_approval: true } }),
      }),
    );
    renderApp(<LaunchSettings />);
    expect(await screen.findByRole("switch", { name: "Allow launch requests" })).not.toBeChecked();
    expect(screen.getByText(REQUESTS_OFF_UNLOCKED_TEXT)).toBeInTheDocument();
  });

  it("stage 4 A1 review R2: 'Lock with Windows Hello' re-approves the current state through Hello", async () => {
    const sent = route("launch/settings", (request) =>
      signedJson(
        request,
        { detail: { error: "hello required", message: "This change needs Windows Hello." } },
        403,
      ),
    );
    const preparedChanges = route("launch/settings/prepare", (request) =>
      signedJson(request, {
        ok: true,
        change_id: LAUNCH_ID,
        nonce: "f".repeat(32),
        summary: `Launch settings change (needs Windows Hello)\nChange: approve the current settings\nSettings digest: ${"a".repeat(64)}`,
        doc_sha256: "a".repeat(64),
        expires_in_s: 300,
        presence: true,
      }),
    );
    useSettings.setState({ privacy: "off" });
    server.use(
      ...agentsHandlers({
        launches: launchesBody({ settings: { requests: false, requests_in_approval: true } }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    await user.click(await screen.findByRole("button", { name: "Lock with Windows Hello" }));
    await screen.findByRole("dialog", { name: "Approve this settings change?" });
    expect(sent).toEqual([{ approve: "current" }]);
    expect(preparedChanges).toEqual([{ change: { approve: "current" }, privacy: "off" }]);
  });

  it("offers no lock button while requests are on or already locked off", async () => {
    server.use(...agentsHandlers({ launches: launchesBody({ settings: { requests: false } }) }));
    renderApp(<LaunchSettings />);
    await screen.findByRole("switch", { name: "Allow launch requests" });
    expect(screen.queryByRole("button", { name: "Lock with Windows Hello" })).toBeNull();
  });
});
