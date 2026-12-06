import { QueryClientProvider } from "@tanstack/react-query";
import { render as rtlRender, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { describe, expect, it, vi } from "vitest";
import type { ReactElement } from "react";
import type { PresenceState } from "@/api/agents";
import { createQueryClient } from "@/api/DataProvider";
import { LaunchSettings } from "@/shell/LaunchSettings";
import { renderApp } from "@/shell/test-utils";
import { AGENTS_BASE, agentsHandlers, launchesBody, presenceBody, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { DEMO_PRESENCE_FINGERPRINT as FP, DEMO_PRESENCE_SPKI_B64 } from "./demoPresenceKey";
import {
  PresenceError,
  type HelloStatus,
  type PresenceErrorCode,
  type PresenceSigner,
} from "./presenceSigner";
import {
  CHANGED_TEXT,
  COLLECTOR_DOWN_TEXT,
  DEMO_KEY_TEXT,
  DEMO_SIGNER_TEXT,
  groupFingerprint,
  HAND_DELETE_TEXT,
  HELLO_FAILED_TEXT,
  MISMATCH_TEXT,
  NOT_ENROLLED_TEXT,
  RESET_TEXT,
  SCOPE_TEXT,
  SecuritySettings,
  UNREADABLE_TEXT,
  UNSUPPORTED_TEXT,
} from "./SecuritySettings";

/** The card asks the query client to refresh the launch settings after an action (B9a fix round M1). */
const render = (ui: ReactElement) =>
  rtlRender(<QueryClientProvider client={createQueryClient()}>{ui}</QueryClientProvider>);

const NONCE = "0123456789abcdef" + "0123456789abcdef";
const OTHER = "e".repeat(64);
const enrolledState = (overrides: Partial<PresenceState> = {}) =>
  presenceBody({
    enrolled: true,
    fingerprint: FP,
    enrolled_at: "2026-11-18T12:00:00.000Z",
    tpm_backed: true,
    ...overrides,
  });

function hello(overrides: Partial<HelloStatus> = {}): HelloStatus {
  return { supported: true, enrolled_here: true, collector_fingerprint: FP, matches: true, ...overrides };
}

/** A Hello stand-in that records what it was asked to sign. */
function fakeSigner(status: HelloStatus | PresenceErrorCode, signError?: PresenceErrorCode) {
  const signed: { purpose: string; message: string }[] = [];
  const signer: PresenceSigner = {
    demo: false,
    status: vi.fn(() =>
      typeof status === "string" ? Promise.reject(new PresenceError(status)) : Promise.resolve(status),
    ),
    enroll: vi.fn(() =>
      Promise.resolve({ public_key_spki_der_b64: DEMO_PRESENCE_SPKI_B64, tpm_backed: true }),
    ),
    sign: vi.fn((purpose: string, message: Uint8Array) => {
      if (signError !== undefined) return Promise.reject(new PresenceError(signError));
      signed.push({ purpose, message: new TextDecoder().decode(message) });
      return Promise.resolve("c2lnbmF0dXJl");
    }),
  };
  return { signer, signed };
}

/** The collector behind server.py: presence state, and the three POST routes (recording their bodies). */
function collector(
  initial: PresenceState,
  after?: PresenceState,
  refusal?: { status: number; error: string },
) {
  let state = initial;
  const posts: { path: string; body: unknown }[] = [];
  server.use(
    http.get(`${AGENTS_BASE}/api/agents/presence`, ({ request }) => signedJson(request, state)),
    ...["challenge", "enrol", "remove"].map((name) =>
      http.post(`${AGENTS_BASE}/api/agents/presence/${name}`, async ({ request }) => {
        const body: unknown = await request.clone().json();
        posts.push({ path: name, body });
        if (name === "challenge") return signedJson(request, { ok: true, nonce: NONCE, expires_in_s: 120 });
        if (refusal !== undefined)
          return signedJson(request, { detail: { message: "no", error: refusal.error } }, refusal.status);
        if (after !== undefined) state = after;
        return signedJson(
          request,
          name === "enrol"
            ? { ok: true, fingerprint: FP, enrolled_at: "2026-11-18T12:00:00.000Z" }
            : { ok: true },
        );
      }),
    ),
  );
  return posts;
}

const region = () => screen.getByRole("region", { name: "Security" });

describe("Settings → Security", () => {
  it("unsupported: says how to set up Hello, offers nothing to click, and states the scope", async () => {
    collector(presenceBody());
    render(<SecuritySettings signer={fakeSigner(hello({ supported: false, matches: false })).signer} />);
    expect(await screen.findByText(UNSUPPORTED_TEXT)).toBeInTheDocument();
    expect(within(region()).queryByRole("button")).toBeNull();
    expect(screen.getByText(SCOPE_TEXT)).toBeInTheDocument();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
  });

  it("not enrolled: Enrol sends the first key as it is (no proof), then shows its fingerprint", async () => {
    const user = userEvent.setup();
    const posts = collector(presenceBody(), enrolledState({ alerts: [] }));
    const { signer, signed } = fakeSigner(hello({ collector_fingerprint: null, matches: false }));
    render(<SecuritySettings signer={signer} />);
    expect(await screen.findByText(NOT_ENROLLED_TEXT)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Enrol Hello key" }));
    expect(await screen.findByTestId("presence-fingerprint")).toHaveTextContent(groupFingerprint(FP));
    expect(posts).toEqual([
      { path: "enrol", body: { public_key_spki_der_b64: DEMO_PRESENCE_SPKI_B64, tpm_backed: true } },
    ]);
    expect(signed).toEqual([]);
  });

  it("enrolled: the fingerprint, the date and TPM, and Remove signs a removal challenge bound to the key", async () => {
    const user = userEvent.setup();
    const posts = collector(enrolledState(), presenceBody());
    const { signer, signed } = fakeSigner(hello());
    render(<SecuritySettings signer={signer} />);
    expect(await screen.findByText("Enrolled")).toBeInTheDocument();
    expect(screen.getByTestId("presence-fingerprint")).toHaveTextContent(groupFingerprint(FP));
    expect(screen.getByText(/TPM-backed: yes/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Remove Hello key" }));
    expect(await screen.findByText(NOT_ENROLLED_TEXT)).toBeInTheDocument();
    expect(posts).toEqual([
      { path: "challenge", body: { purpose: "mc-remove-v1", bind: FP } },
      { path: "remove", body: { nonce: NONCE, signature: "c2lnbmF0dXJl" } },
    ]);
    expect(signed).toEqual([{ purpose: "mc-remove-v1", message: `${NONCE}\0${FP}` }]);
  });

  it("a mismatch: the dashboard's key is not this device's; launches stay off; no Remove, the way out is by hand", async () => {
    collector(enrolledState({ fingerprint: OTHER }));
    const { signer } = fakeSigner(hello({ collector_fingerprint: OTHER, matches: false }));
    render(<SecuritySettings signer={signer} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(MISMATCH_TEXT);
    expect(screen.getByText(HAND_DELETE_TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove Hello key" })).toBeNull();
    expect(screen.getByText("Off")).toBeInTheDocument();
  });

  it("Rust refusing the collector's key (the demo key in the app) is a mismatch too", async () => {
    collector(enrolledState());
    render(<SecuritySettings signer={fakeSigner("mismatch").signer} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(MISMATCH_TEXT);
  });

  it("changed outside the dashboard: Re-confirm signs an enrolment challenge with the same key", async () => {
    const user = userEvent.setup();
    const posts = collector(enrolledState({ off_reason: "changed" }), enrolledState());
    const { signer, signed } = fakeSigner(hello());
    render(<SecuritySettings signer={signer} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(CHANGED_TEXT);
    await user.click(screen.getByRole("button", { name: "Re-confirm with Hello" }));
    expect(await screen.findByText("Enrolled")).toBeInTheDocument();
    expect(posts).toEqual([
      { path: "challenge", body: { purpose: "mc-enrol-v1", bind: FP } },
      {
        path: "enrol",
        body: {
          public_key_spki_der_b64: DEMO_PRESENCE_SPKI_B64,
          tpm_backed: true,
          nonce: NONCE,
          signature: "c2lnbmF0dXJl",
        },
      },
    ]);
    expect(signed).toEqual([{ purpose: "mc-enrol-v1", message: `${NONCE}\0${FP}` }]);
  });

  it.each([
    [
      "a deletion",
      presenceBody({ off_reason: "changed" }),
      hello({ collector_fingerprint: null, matches: false }),
    ],
    [
      "a swapped-in key",
      enrolledState({ off_reason: "changed", fingerprint: OTHER }),
      hello({ matches: false }),
    ],
  ] as const)(
    "changed by %s: Re-confirm signs with this device's key (never the first-key rule)",
    async (_name, state, status) => {
      const user = userEvent.setup();
      const posts = collector(state, enrolledState());
      const { signer, signed } = fakeSigner(status);
      render(<SecuritySettings signer={signer} />);
      expect(await screen.findByRole("alert")).toHaveTextContent(CHANGED_TEXT);
      expect(screen.queryByRole("button", { name: "Enrol Hello key" })).toBeNull();
      expect(screen.getByText(HAND_DELETE_TEXT)).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Re-confirm with Hello" }));
      await waitFor(() => {
        expect(posts.map((post) => post.path)).toEqual(["challenge", "enrol"]);
      });
      expect(posts[0]?.body).toEqual({ purpose: "mc-enrol-v1", bind: FP });
      expect(signed).toEqual([{ purpose: "mc-enrol-v1", message: `${NONCE}\0${FP}` }]);
    },
  );

  it.each([
    ["unreadable", UNREADABLE_TEXT],
    ["demo_key", DEMO_KEY_TEXT],
  ] as const)("off (%s): says why, offers Re-confirm and how to start over", async (reason, text) => {
    collector(enrolledState({ off_reason: reason }));
    render(<SecuritySettings signer={fakeSigner(hello()).signer} />);
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByText(HAND_DELETE_TEXT)).toBeInTheDocument();
    expect(
      within(region())
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Re-confirm with Hello"]);
  });

  it("the collector down: says so", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/presence`, ({ request }) =>
        signedJson(request, { detail: { message: "down", error: "collector down" } }, 503),
      ),
    );
    render(<SecuritySettings signer={fakeSigner(hello()).signer} />);
    expect(await screen.findByText(COLLECTOR_DOWN_TEXT)).toBeInTheDocument();
  });

  it("Hello failing to answer: Check again asks again", async () => {
    const user = userEvent.setup();
    collector(enrolledState());
    const { signer } = fakeSigner("failed");
    const status = vi.spyOn(signer, "status");
    render(<SecuritySettings signer={signer} />);
    expect(await screen.findByText(HELLO_FAILED_TEXT)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => {
      expect(status).toHaveBeenCalledTimes(2);
    });
  });

  it("a cancelled Hello changes nothing and says so", async () => {
    const user = userEvent.setup();
    const posts = collector(enrolledState());
    render(<SecuritySettings signer={fakeSigner(hello(), "cancelled").signer} />);
    await user.click(await screen.findByRole("button", { name: "Remove Hello key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Windows Hello was cancelled. Nothing changed.",
    );
    expect(posts.map((p) => p.path)).toEqual(["challenge"]);
  });

  it("a refused proof is a fixed sentence", async () => {
    const user = userEvent.setup();
    collector(enrolledState(), undefined, { status: 403, error: "proof refused" });
    render(<SecuritySettings signer={fakeSigner(hello()).signer} />);
    await user.click(await screen.findByRole("button", { name: "Remove Hello key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The collector refused the Hello signature.");
  });

  it.each(["reset needed", "key exists"])(
    "no accepted key can confirm this one (%s): says how to start over",
    async (error) => {
      const user = userEvent.setup();
      collector(presenceBody({ off_reason: "changed" }), undefined, { status: 409, error });
      render(
        <SecuritySettings
          signer={fakeSigner(hello({ collector_fingerprint: null, matches: false })).signer}
        />,
      );
      await user.click(await screen.findByRole("button", { name: "Re-confirm with Hello" }));
      await waitFor(() => {
        expect(screen.getAllByRole("alert").map((a) => a.textContent)).toContain(
          `${RESET_TEXT} ${HAND_DELETE_TEXT}`,
        );
      });
    },
  );

  it("the scope says detection, not prevention, and names the stop-and-replace gap", async () => {
    collector(enrolledState());
    render(<SecuritySettings signer={fakeSigner(hello()).signer} />);
    expect(await screen.findByText(SCOPE_TEXT)).toBeInTheDocument();
    expect(SCOPE_TEXT).toMatch(/detects tampering, it doesn't prevent it/);
    expect(SCOPE_TEXT).toMatch(/stop the collector and replace both of its files/);
    expect(HAND_DELETE_TEXT).toMatch(
      /stop the collector, delete presence-key\.json and presence-state\.json/,
    );
  });

  it("lists the collector's alerts, newest first", async () => {
    collector(
      enrolledState({
        alerts: [
          {
            alert_id: "00000000-0000-4000-8000-000000000001",
            kind: "enrolled",
            raised_at: "2026-11-18T12:00:00.000Z",
          },
          {
            alert_id: "00000000-0000-4000-8000-000000000002",
            kind: "changed",
            raised_at: "2026-11-18T13:00:00.000Z",
          },
        ],
      }),
    );
    render(<SecuritySettings signer={fakeSigner(hello()).signer} />);
    const list = await screen.findByRole("list", { name: "Hello key alerts" });
    const items = within(list).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("The Hello key changed outside the dashboard");
    expect(items[1]).toHaveTextContent("A Hello key was enrolled");
  });

  it("the demo signer is labelled", async () => {
    collector(presenceBody());
    const { signer } = fakeSigner(hello({ collector_fingerprint: null, matches: false }));
    render(<SecuritySettings signer={{ ...signer, demo: true }} />);
    expect(await screen.findByText(DEMO_SIGNER_TEXT)).toBeInTheDocument();
  });

  // B9a fix round M1: the collector's approval check depends on the enrolled key (unapproved while there is none), so an
  // enrol or a removal must refresh the Launch card at once. waitFor / findBy wait 1 s, well inside the launches poll
  // (5 s): only the card's invalidation can make these pass.
  function launchCard(approvedAtStart: boolean) {
    const answer = { approved: approvedAtStart };
    server.use(
      ...agentsHandlers({
        get launches() {
          return launchesBody({ settings_approved: answer.approved });
        },
      }),
    );
    return answer;
  }
  const approveButton = (launch: HTMLElement) =>
    within(launch).queryByRole("button", { name: "Review and approve" });

  it("B9a fix round M1: an enrol refreshes the Launch card at once, not at its next poll", async () => {
    const answer = launchCard(false);
    collector(presenceBody(), enrolledState({ alerts: [] }));
    const user = userEvent.setup();
    const { signer } = fakeSigner(hello({ collector_fingerprint: null, matches: false }));
    renderApp(
      <>
        <SecuritySettings signer={signer} />
        <LaunchSettings />
      </>,
    );
    const launch = await screen.findByRole("region", { name: "Launch" });
    await waitFor(() => {
      expect(approveButton(launch)).not.toBeNull();
    });
    answer.approved = true; // what the next answer says once the key is enrolled
    await user.click(await screen.findByRole("button", { name: "Enrol Hello key" }));
    await waitFor(() => {
      expect(approveButton(launch)).toBeNull();
    });
  });

  it("B9a fix round M1: a removal refreshes the Launch card at once too", async () => {
    const answer = launchCard(true);
    collector(enrolledState(), presenceBody());
    const user = userEvent.setup();
    renderApp(
      <>
        <SecuritySettings signer={fakeSigner(hello()).signer} />
        <LaunchSettings />
      </>,
    );
    const launch = await screen.findByRole("region", { name: "Launch" });
    expect(await within(launch).findByRole("button", { name: "Save limits" })).toBeInTheDocument();
    expect(approveButton(launch)).toBeNull();
    answer.approved = false; // no key: the approved doc no longer verifies
    await user.click(await screen.findByRole("button", { name: "Remove Hello key" }));
    await waitFor(() => {
      expect(approveButton(launch)).not.toBeNull();
    });
  });
});
