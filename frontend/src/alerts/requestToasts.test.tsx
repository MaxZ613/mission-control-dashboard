import { act, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { agentsHandlers, launchesBody, launchRequest } from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { recordingNotifier, type Notifier, type ToastLog } from "./notifier";
import {
  EMPTY_REQUEST_STATE,
  planRequestToast,
  REQUEST_THROTTLE_MS,
  REQUEST_TOAST_ID,
  REQUEST_TOAST_TITLE,
  requestToastDue,
  useRequestToasts,
} from "./requestToasts";
import { TOAST_BODY } from "./text";

/* B8c: the launch-request toast: fixed text, at most one per 5 minutes, none while the user looks at the Agents page. */

const A = "5e6f7a8b-0000-4000-8000-00000000000a";
const B = "5e6f7a8b-0000-4000-8000-00000000000b";
const C = "5e6f7a8b-0000-4000-8000-00000000000c";
const T = 1_800_000_000_000;
const on = { enabled: true, looking: false };

describe("planRequestToast", () => {
  it("shows once for new requests, never again for the same ones", () => {
    const first = planRequestToast(EMPTY_REQUEST_STATE, [A], T, on);
    expect(first.show).toBe(true);
    const again = planRequestToast(first.state, [A], T + REQUEST_THROTTLE_MS * 2, on);
    expect(again.show).toBe(false);
  });

  it("holds a new request back for 5 minutes after a toast, then shows it", () => {
    const first = planRequestToast(EMPTY_REQUEST_STATE, [A], T, on).state;
    const held = planRequestToast(first, [A, B], T + 60_000, on);
    expect(held.show).toBe(false);
    expect(requestToastDue(held.state, [A, B])).toBe(T + REQUEST_THROTTLE_MS);
    const later = planRequestToast(held.state, [A, B], T + REQUEST_THROTTLE_MS, on);
    expect(later.show).toBe(true);
    expect(requestToastDue(later.state, [A, B])).toBeNull();
  });

  it("a flood of requests makes one toast", () => {
    let state = EMPTY_REQUEST_STATE;
    let shown = 0;
    const open: string[] = [];
    for (const [i, id] of [A, B, C].entries()) {
      open.push(id);
      const step = planRequestToast(state, open, T + i * 1000, on);
      state = step.state;
      if (step.show) shown += 1;
    }
    expect(shown).toBe(1);
  });

  it("looking at the Agents page, or toasts off, marks them seen without a toast", () => {
    const looked = planRequestToast(EMPTY_REQUEST_STATE, [A], T, { enabled: true, looking: true });
    expect(looked.show).toBe(false);
    expect(planRequestToast(looked.state, [A], T + 1, on).show).toBe(false);
    const off = planRequestToast(EMPTY_REQUEST_STATE, [A], T, { enabled: false, looking: false });
    expect(off.show).toBe(false);
    expect(planRequestToast(off.state, [A], T + 1, on).show).toBe(false);
  });

  it("forgets closed requests (a new one with a new id is new)", () => {
    const first = planRequestToast(EMPTY_REQUEST_STATE, [A], T, on).state;
    const closed = planRequestToast(first, [], T + 1, on).state;
    expect(closed.seen.size).toBe(0);
    expect(planRequestToast(closed, [B], T + REQUEST_THROTTLE_MS, on).show).toBe(true);
  });
});

describe("useRequestToasts", () => {
  let log: ToastLog;
  let notifier: Notifier;
  beforeEach(() => {
    useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
    log = { shown: [], click: () => undefined, permission: "granted" };
    notifier = recordingNotifier(log);
  });

  function Harness({ looking, granted }: { looking: boolean; granted: boolean | null }) {
    useRequestToasts({ looking, granted, notifier, now: () => T });
    return null;
  }

  it("shows the fixed toast when a request is open, and nothing that names it", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({ requests: [launchRequest({ template_id: "implementer" })] }),
      }),
    );
    renderWithData(<Harness looking={false} granted />);
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(log.shown[0]).toEqual({ id: REQUEST_TOAST_ID, title: REQUEST_TOAST_TITLE, body: TOAST_BODY });
    expect(JSON.stringify(log.shown)).not.toMatch(/implementer|demo-step|Orion/);
  });

  it("shows nothing while the user looks, when the kind is off, or before the permission is known", async () => {
    server.use(...agentsHandlers({ launches: launchesBody({ requests: [launchRequest()] }) }));
    const looking = renderWithData(<Harness looking granted />);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    looking.unmount();
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, request: false } });
    const off = renderWithData(<Harness looking={false} granted />);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    off.unmount();
    useSettings.setState({ notifications: DEFAULT_SETTINGS.notifications });
    renderWithData(<Harness looking={false} granted={null} />);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(log.shown).toEqual([]);
  });
});
