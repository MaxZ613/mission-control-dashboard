import { StrictMode, useEffect } from "react";
import { act, waitFor } from "@testing-library/react";
import { create } from "zustand";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentsAttention, Alert } from "@/api/agents";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { useSource } from "@/api/useSource";
import {
  AGENTS_BASE,
  alertFor,
  attentionBody,
  attentionItem,
  launchesBody,
  launchRequest,
  signedJson,
  yourTurnItem,
} from "@/test/agents";
import { fakeAudio, type FakeAudio } from "@/test/fakeAudio";
import { DEFAULT_SOUND, type SoundSettings } from "@/settings/schema";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { PRESENCE_TOAST_ID } from "@/security/usePresenceAlerts";
import { useAlertHighlight } from "./highlight";
import { REQUEST_TOAST_ID } from "./requestToasts";
import { recordingNotifier, type Notifier, type ToastLog } from "./notifier";
import { usePermission } from "./permission";
import { AlertScheduler, GROUP_WINDOW_MS, SEEN_KEY } from "./scheduler";
import { peakGain, setAudioFactory, SOUND_COOLDOWN_MS } from "./sound";
import { groupText, TOAST_BODY } from "./text";
import { useAlertToasts, type AlertToastsOptions } from "./useAlertToasts";

/* The hook against MSW's signed attention answers and a recording notifier (no OS toast, ever). */

const vega = attentionItem({ run_id: "r-vega", project: "Vega", reason: "waiting_approval" });
const lyra = attentionItem({ run_id: "r-lyra", project: "Lyra", reason: "waiting_input" });
const gone = attentionItem({ run_id: "r-gone", project: "Gone", reason: "failed" });

let answer: AgentsAttention = attentionBody([]);
let log: ToastLog;
let notifier: Notifier;
let focused = false;
let visibility: DocumentVisibilityState = "visible";
/** The hook's clock: tests move it past the grouping window, so a new alert is shown at once. */
const clock = { t: 1_800_000_000_000 };
/** A grouping window short enough to wait for in real time (the burst test). */
const WINDOW = 400;
const later = () => {
  clock.t += GROUP_WINDOW_MS + 1;
};

function setWindow(hasFocus: boolean, state: DocumentVisibilityState = "visible") {
  focused = hasFocus;
  visibility = state;
  act(() => {
    window.dispatchEvent(new Event(hasFocus ? "focus" : "blur"));
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

/** Which page is open (the shell's view), changed by the test without re-rendering the providers. */
const page = create<{ agentsVisible: boolean }>()(() => ({ agentsVisible: false }));

/** The alerts of the answer the hook last rendered with, whole (b9b: `refetch` waits for it, not for a fixed delay).
 * Written in an effect, so after the render that the hook's own effects ran in. */
const seen: { alerts: string | null } = { alerts: null };
const alertsOf = (body: Pick<AgentsAttention, "alerts">) => JSON.stringify(body.alerts);

function Harness(props: Omit<AlertToastsOptions, "agentsVisible">) {
  const agentsVisible = page((s) => s.agentsVisible);
  const data = useSource("agents-attention").data;
  useAlertToasts({ ...props, agentsVisible });
  useEffect(() => {
    seen.alerts = data === null ? null : alertsOf(data);
  }, [data]);
  return null;
}

function mount(overrides: Partial<AlertToastsOptions> = {}) {
  const openAgents = vi.fn();
  const { agentsVisible = false, ...rest } = overrides;
  page.setState({ agentsVisible });
  const props: Omit<AlertToastsOptions, "agentsVisible"> = {
    openAgents,
    notifier,
    scheduler: new AlertScheduler(window.localStorage),
    now: () => clock.t,
    ...rest,
  };
  const harness = renderWithData(<Harness {...props} />);
  const refetch = async (next: AgentsAttention) => {
    // b9b (flake at the cause): React Query cancels a running fetch for an invalidation only once the query has data;
    // before the first answer the invalidation joins that fetch, which had read the OLD answer, and the new one waited
    // for the next poll (past the test's timeout). Under load the first fetch was still running here. So: the first
    // answer first, then the new one.
    await waitFor(() => {
      expect(seen.alerts).not.toBeNull();
    });
    answer = next;
    await act(async () => {
      await harness.queryClient.invalidateQueries();
    });
    // and the hook must have rendered with it: a fixed 10 ms wait let a test change the focus or the page first
    await waitFor(() => {
      expect(seen.alerts).toBe(alertsOf(next));
    });
  };
  const rerender = (next: { agentsVisible: boolean }) => {
    act(() => {
      page.setState(next);
    });
  };
  return { ...harness, openAgents, refetch, rerender };
}

const titles = () => log.shown.map((t) => t.title);

beforeEach(() => {
  seen.alerts = null;
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  usePermission.setState({ state: null });
  useAlertHighlight.getState().clear();
  answer = attentionBody([]);
  log = { shown: [], click: () => undefined, permission: "granted" };
  notifier = recordingNotifier(log);
  focused = false;
  visibility = "visible";
  vi.spyOn(document, "hasFocus").mockImplementation(() => focused);
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
  server.use(http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)));
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("useAlertToasts", () => {
  it("at start: one summary toast for every waiting run, with fixed text and no name", async () => {
    answer = attentionBody([vega, lyra]);
    mount();
    await waitFor(() => {
      expect(titles()).toEqual(["2 agents need you"]);
    });
    expect(log.shown[0]?.body).toBe(TOAST_BODY);
  });

  it("a new alert while the app runs is one toast, named at privacy off; the privacy level is read when it is shown", async () => {
    const h = mount();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([]));
    await h.refetch(attentionBody([vega]));
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval"]);
    });
    // the answer still names the project (as if fetched at off), but the level in force now is semi: no name
    act(() => {
      useSettings.setState({ privacy: "semi" });
    });
    later();
    await h.refetch(attentionBody([vega, lyra], { alerts: [alertFor(vega), alertFor(lyra)] }));
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval", "An agent needs input"]);
    });
  });

  it("is silent while the window has focus AND the Agents page is open, and that acknowledges every alert", async () => {
    setWindow(true);
    answer = attentionBody([vega]);
    const h = mount({ agentsVisible: true });
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([vega, lyra]));
    setWindow(false);
    h.rerender({ agentsVisible: false });
    await h.refetch(attentionBody([vega, lyra]));
    expect(log.shown).toEqual([]); // acknowledged: never shown later, though they still wait
  });

  it("shows while minimized on the Agents page, and while focused on another page", async () => {
    setWindow(false, "hidden");
    const h = mount({ agentsVisible: true });
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([]));
    await h.refetch(attentionBody([vega]));
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval"]);
    });
    setWindow(true);
    h.rerender({ agentsVisible: false });
    later();
    await h.refetch(attentionBody([vega, gone], { alerts: [alertFor(vega), alertFor(gone)] }));
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval", "Gone failed"]);
    });
  });

  it("the per-kind switches and the main switch keep their kinds out of toasts", async () => {
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, input: false } });
    const h = mount();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([]));
    await h.refetch(attentionBody([lyra]));
    later();
    await h.refetch(attentionBody([lyra, vega]));
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval"]);
    });
    act(() => {
      useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    });
    later();
    await h.refetch(attentionBody([lyra, vega, gone]));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(titles()).toEqual(["Vega needs approval"]);
  });

  it("with the permission denied nothing is shown and nothing is asked", async () => {
    log.permission = "denied";
    const request = vi.spyOn(notifier, "request");
    answer = attentionBody([vega]);
    const h = mount();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("denied");
    });
    await h.refetch(attentionBody([vega, lyra]));
    expect(log.shown).toEqual([]);
    expect(request).not.toHaveBeenCalled();
  });

  it("waits for the permission before the start-up summary (it is not lost while the answer is pending)", async () => {
    let grant: (value: "granted") => void = () => undefined;
    const slow: Notifier = {
      ...notifier,
      permission: () =>
        new Promise((resolve) => {
          grant = resolve;
        }),
    };
    answer = attentionBody([vega]);
    const h = mount({ notifier: slow });
    await waitFor(() => {
      expect(h.queryClient.getQueryData(["agents-attention", "off"])).toBeDefined();
    });
    expect(log.shown).toEqual([]);
    act(() => {
      grant("granted");
    });
    await waitFor(() => {
      expect(titles()).toEqual(["An agent needs you"]);
    });
  });

  it("a click opens the Agents page with the toast's run(s) highlighted; an unknown toast opens it plain", async () => {
    answer = attentionBody([vega, lyra]);
    const h = mount();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    const id = log.shown[0]?.id ?? -1;
    act(() => {
      log.click(id);
    });
    expect(h.openAgents).toHaveBeenCalledTimes(1);
    expect(useAlertHighlight.getState().runIds).toEqual(["r-vega", "r-lyra"]);
    act(() => {
      log.click(id, "approve"); // a toast button (stage 4a) is not a click on the toast
    });
    expect(h.openAgents).toHaveBeenCalledTimes(1);
    act(() => {
      useAlertHighlight.getState().clear();
      log.click(1); // the test toast, or one from before a reload
      log.click(null);
    });
    expect(h.openAgents).toHaveBeenCalledTimes(3);
    expect(useAlertHighlight.getState().runIds).toEqual([]);
    h.unmount();
    act(() => {
      log.click(id);
    });
    expect(h.openAgents).toHaveBeenCalledTimes(3); // the listener is gone with the hook
  });

  it("a click on a Hello key toast opens Settings → Launch & approvals, a request toast the Agents page (b9b F1)", async () => {
    expect(PRESENCE_TOAST_ID).not.toBe(REQUEST_TOAST_ID);
    answer = attentionBody([]);
    const openSettings = vi.fn();
    const h = mount({ openSettings });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10)); // the click listener is registered asynchronously
    });
    act(() => {
      log.click(PRESENCE_TOAST_ID);
    });
    expect(openSettings).toHaveBeenCalledWith("launch");
    expect(h.openAgents).not.toHaveBeenCalled();
    act(() => {
      log.click(REQUEST_TOAST_ID);
    });
    expect(h.openAgents).toHaveBeenCalledTimes(1);
    expect(openSettings).toHaveBeenCalledTimes(1);
  });

  it("a burst of 50 new alerts within a second is at most two toasts", async () => {
    // B9a: the hook's clock is the test's (not Date.now), so "within one window" holds however long the refetches take:
    // on a loaded machine six real-time refetches outlasted the 400 ms window and the group flushed mid-burst
    const h = mount({ scheduler: new AlertScheduler(window.localStorage, WINDOW) });
    later();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([]));
    const items = Array.from({ length: 50 }, (_, n) =>
      attentionItem({ run_id: `r-${String(n)}`, project: "Orion" }),
    );
    for (let n = 1; n <= 50; n += 10) await h.refetch(attentionBody(items.slice(0, n))); // within one window
    await h.refetch(attentionBody(items));
    expect(titles()).toEqual(["Orion needs approval"]);
    // the window ends: the group's timer (a real-time WINDOW; a tick that finds the window still open re-arms) shows it
    clock.t += WINDOW + 1;
    await waitFor(() => {
      expect(titles()).toEqual(["Orion needs approval", "49 agents need you"]);
    });
    await new Promise((resolve) => setTimeout(resolve, 3 * WINDOW));
    expect(log.shown).toHaveLength(2);
  });

  it("a group whose timer fires after the user reached the Agents page is acknowledged, not shown", async () => {
    const h = mount({ scheduler: new AlertScheduler(window.localStorage, WINDOW) }); // B9a: the test's clock, as above
    later();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
    });
    await h.refetch(attentionBody([]));
    await h.refetch(attentionBody([vega]));
    await h.refetch(attentionBody([vega, lyra])); // waits for the end of the window
    expect(titles()).toEqual(["Vega needs approval"]);
    // the window is in front now, but its focus event has not been handled yet; the Agents page opens
    focused = true;
    h.rerender({ agentsVisible: true });
    clock.t += WINDOW + 1; // the window is over: the timer's next tick would show the group, so it acknowledges it
    await new Promise((resolve) => setTimeout(resolve, 3 * WINDOW));
    expect(titles()).toEqual(["Vega needs approval"]);
    // and what was acknowledged is not shown later either
    setWindow(false);
    h.rerender({ agentsVisible: false });
    await new Promise((resolve) => setTimeout(resolve, 3 * WINDOW));
    expect(titles()).toEqual(["Vega needs approval"]);
  });

  it("never shows an alert twice across a remount (a reload) on the same storage", async () => {
    answer = attentionBody([vega]);
    const first = mount();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    first.unmount();
    mount();
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(log.shown).toHaveLength(1);
  });

  it("under StrictMode (effects mounted twice): one summary toast and one click listener", async () => {
    answer = attentionBody([vega, lyra]);
    let listeners = 0;
    const counting: Notifier = {
      ...notifier,
      onClick: async (callback) => {
        listeners += 1;
        const off = await notifier.onClick(callback);
        return () => {
          listeners -= 1;
          off();
        };
      },
    };
    const openAgents = vi.fn();
    page.setState({ agentsVisible: false });
    renderWithData(
      <StrictMode>
        <Harness
          openAgents={openAgents}
          notifier={counting}
          scheduler={new AlertScheduler(window.localStorage)}
          now={() => clock.t}
        />
      </StrictMode>,
    );
    await waitFor(() => {
      expect(titles()).toEqual(["2 agents need you"]);
    });
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(titles()).toEqual(["2 agents need you"]);
    expect(listeners).toBe(1);
    act(() => {
      log.click(log.shown[0]?.id ?? null);
    });
    expect(openAgents).toHaveBeenCalledTimes(1);
  });

  it("the attention answer is polled in the background too (toasts matter most while minimized)", async () => {
    answer = attentionBody([vega]);
    const { queryClient } = mount();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    const query = queryClient.getQueryCache().find({ queryKey: ["agents-attention", "off"] });
    const options = query?.observers[0]?.options;
    expect(options?.refetchIntervalInBackground).toBe(true);
    expect(options?.refetchInterval).toBe(15_000);
  });

  it("uses the shared alert shape: no actions in stage 3", () => {
    const a: Alert = alertFor(vega);
    expect(a.actions).toEqual([]);
  });
});

describe("wi-m: the server's warm-up", () => {
  const resolved = attentionItem({ run_id: "r-resolved", project: "Resolved", reason: "waiting_approval" });
  const state = (h: ReturnType<typeof mount>) => h.queryClient.getQueryState(["agents-attention", "off"]);
  const serveNext = async (h: ReturnType<typeof mount>, next: AgentsAttention) => {
    answer = next;
    await act(async () => {
      await h.queryClient.invalidateQueries();
    });
    await waitFor(() => {
      expect(h.queryClient.getQueryData(["agents-attention", "off"])).toMatchObject({ warmup: next.warmup });
    });
  };

  it("no toast from a loading or a late answer (even one carrying alerts); the first ready one is the start-up summary of the waits still open", async () => {
    // a wait read before its answer (resolved) and one still open (vega): the server serves no alerts until it has read
    // its store to the head; the client holds to that even if an answer carried some
    answer = attentionBody([resolved, vega], { warmup: "loading", partial: true });
    const h = mount();
    await waitFor(() => {
      expect(usePermission.getState().state).toBe("granted");
      expect(state(h)?.status).toBe("success");
    });
    later();
    await serveNext(h, attentionBody([resolved, vega], { warmup: "late", partial: true }));
    later();
    expect(log.shown).toEqual([]);
    expect(window.localStorage.getItem(SEEN_KEY) ?? "").not.toContain("r-resolved"); // never even marked as handled
    await serveNext(h, attentionBody([vega])); // ready: the resolved wait is gone, the open one is there
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(titles()).toEqual([groupText(["approval"])]); // the start-up summary (the first answer it saw), never a name
    expect(window.localStorage.getItem(SEEN_KEY) ?? "").not.toContain("r-resolved");
  });

  it("while the Agents page is open during the warm-up, nothing is acknowledged from a loading or late answer", async () => {
    setWindow(true);
    answer = attentionBody([resolved], { warmup: "late", partial: true });
    const h = mount({ agentsVisible: true });
    await waitFor(() => {
      expect(state(h)?.status).toBe("success");
    });
    expect(window.localStorage.getItem(SEEN_KEY) ?? "").not.toContain("a-r-resolved");
  });
});

/* 5.2 SA: the chime, fed by the same rises as the toasts. A fake audio context records what would have played. */

describe("useAlertToasts: the chime (5.2 SA)", () => {
  let audio: FakeAudio;
  beforeEach(() => {
    audio = fakeAudio();
    setAudioFactory(audio.factory);
  });
  afterEach(() => {
    setAudioFactory(undefined);
  });
  const sounds = () => audio.chimes.map((notes) => (notes.length === 2 ? "needs" : "turn"));
  const done: Alert = {
    alert_id: "a-r-done",
    run_id: "r-done",
    kind: "finished",
    raised_at: "2026-11-16T11:55:00.000Z",
    project: "Lyra",
    actions: [],
  };
  const finished = (extra: Partial<AgentsAttention> = {}) =>
    attentionBody([], { your_turn: [yourTurnItem()], alerts: [done], ...extra });
  const setSound = (patch: Partial<SoundSettings>) => {
    act(() => {
      const current = useSettings.getState().notifications;
      useSettings.setState({ notifications: { ...current, sound: { ...current.sound, ...patch } } });
    });
  };
  const settle = () => new Promise((resolve) => setTimeout(resolve, 50));
  const started = async (h: ReturnType<typeof mount>) => {
    await waitFor(() => {
      expect(usePermission.getState().state).not.toBeNull();
    });
    await h.refetch(answer);
  };

  it("a needs-you rise chimes once; what was open at start chimes nothing; the same answer again nothing", async () => {
    answer = attentionBody([vega]);
    const h = mount();
    await started(h);
    expect(sounds()).toEqual([]); // vega was there at start: the baseline
    later();
    await h.refetch(attentionBody([vega, lyra]));
    expect(sounds()).toEqual(["needs"]);
    expect(audio.chimes[0]?.[0]?.peak).toBeCloseTo(peakGain("needs", DEFAULT_SOUND.volume));
    later();
    await h.refetch(attentionBody([lyra, vega]));
    await settle();
    expect(sounds()).toEqual(["needs"]);
  });

  it("several items rising together chime once", async () => {
    const h = mount();
    await started(h);
    await h.refetch(attentionBody([vega, lyra, gone]));
    expect(sounds()).toEqual(["needs"]);
  });

  it("the cool-down: a rise within 10 s of the last chime is silent, a rise after it chimes", async () => {
    const h = mount();
    await started(h);
    await h.refetch(attentionBody([vega]));
    clock.t += SOUND_COOLDOWN_MS - 1;
    await h.refetch(attentionBody([vega, lyra]));
    expect(sounds()).toEqual(["needs"]);
    clock.t += 1;
    await h.refetch(attentionBody([vega, lyra, gone]));
    expect(sounds()).toEqual(["needs", "needs"]);
  });

  it("your turn is off by default; switched on it plays the softer, lower chime", async () => {
    const h = mount();
    await started(h);
    await h.refetch(finished());
    await settle();
    expect(sounds()).toEqual([]);
    setSound({ turn: true });
    later();
    await h.refetch(finished({ alerts: [done, { ...done, alert_id: "a-r-done-2", run_id: "r-done-2" }] }));
    expect(sounds()).toEqual(["turn"]);
    const [note] = audio.chimes[0] ?? [];
    expect(note?.frequency).toBe(440);
    expect(note?.peak).toBeCloseTo(peakGain("needs", DEFAULT_SOUND.volume) / 2);
  });

  it("the off switch silences needs you, and the volume set reaches the gain", async () => {
    setSound({ needs: false });
    const h = mount();
    await started(h);
    await h.refetch(attentionBody([vega]));
    await settle();
    expect(sounds()).toEqual([]);
    setSound({ needs: true, volume: 90 });
    later();
    await h.refetch(attentionBody([vega, lyra]));
    expect(sounds()).toEqual(["needs"]);
    expect(audio.chimes[0]?.[1]?.peak).toBeCloseTo(peakGain("needs", 90));
  });

  it("chimes with the toasts off and with the permission denied (it is the app's own sound)", async () => {
    log.permission = "denied";
    const h = mount();
    await started(h);
    await h.refetch(attentionBody([vega]));
    expect(sounds()).toEqual(["needs"]);
    act(() => {
      useSettings.setState({
        notifications: { ...useSettings.getState().notifications, enabled: false },
      });
    });
    later();
    await h.refetch(attentionBody([vega, lyra]));
    expect(sounds()).toEqual(["needs", "needs"]);
    expect(log.shown).toEqual([]);
  });

  it("with the Agents page in front: needs you still chimes, your turn does not", async () => {
    setSound({ turn: true });
    setWindow(true);
    const h = mount({ agentsVisible: true });
    await started(h);
    await h.refetch(finished());
    await settle();
    expect(sounds()).toEqual([]);
    later();
    await h.refetch(finished({ alerts: [done, alertFor(vega)], items: [vega], count: 1 }));
    expect(sounds()).toEqual(["needs"]);
    expect(log.shown).toEqual([]); // the toasts stay quiet there
  });

  it("a new launch request chimes (needs you); the requests open at start do not", async () => {
    const first = launchRequest({ request_id: "5e6f7a8b-0000-4000-8000-0000000000a1" });
    let launches = launchesBody({ requests: [first] });
    let served = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) => {
        served += 1;
        return signedJson(request, launches);
      }),
    );
    const h = mount();
    await started(h);
    await waitFor(() => {
      expect(served).toBeGreaterThan(0);
    });
    await settle();
    expect(sounds()).toEqual([]);
    launches = launchesBody({
      requests: [first, launchRequest({ request_id: "5e6f7a8b-0000-4000-8000-0000000000a2" })],
    });
    await act(async () => {
      await h.queryClient.invalidateQueries();
    });
    await waitFor(() => {
      expect(sounds()).toEqual(["needs"]);
    });
  });

  it("with needs you off, the launch requests are not even read for the chime", async () => {
    setSound({ needs: false });
    useSettings.setState({
      notifications: { ...useSettings.getState().notifications, request: false },
    });
    let served = 0;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) => {
        served += 1;
        return signedJson(request, launchesBody());
      }),
    );
    const h = mount();
    await started(h);
    await settle();
    expect(served).toBe(0);
  });

  it("a decision (a loop's promotion card, counted but not an item) chimes when the count of them grows", async () => {
    answer = attentionBody([vega], { count: 2 }); // one card waiting at start
    const h = mount();
    await started(h);
    expect(sounds()).toEqual([]);
    await h.refetch(attentionBody([vega], { count: 1, generated_at: "2026-11-16T12:00:01+00:00" })); // decided
    later();
    await h.refetch(attentionBody([vega], { count: 2, generated_at: "2026-11-16T12:00:02+00:00" })); // a new card
    await waitFor(() => {
      expect(sounds()).toEqual(["needs"]);
    });
  });

  it("never chimes twice for an item across a remount (a reload) on the same storage", async () => {
    const first = mount();
    await started(first);
    await first.refetch(attentionBody([vega]));
    expect(sounds()).toEqual(["needs"]);
    first.unmount();
    seen.alerts = null;
    later();
    const second = mount();
    await waitFor(() => {
      expect(seen.alerts).not.toBeNull();
    });
    await second.refetch(attentionBody([vega, lyra]));
    expect(sounds()).toEqual(["needs", "needs"]); // lyra is new; vega, already chimed, is not again
    second.unmount();
    seen.alerts = null;
    later();
    mount();
    await waitFor(() => {
      expect(seen.alerts).not.toBeNull();
    });
    await settle();
    expect(sounds()).toEqual(["needs", "needs"]);
  });

  it("under StrictMode (effects run twice): one chime per rise", async () => {
    page.setState({ agentsVisible: false });
    const h = renderWithData(
      <StrictMode>
        <Harness
          openAgents={vi.fn()}
          notifier={notifier}
          scheduler={new AlertScheduler(window.localStorage)}
          now={() => clock.t}
        />
      </StrictMode>,
    );
    await waitFor(() => {
      expect(seen.alerts).toBe(alertsOf(attentionBody([])));
    });
    await waitFor(() => {
      expect(usePermission.getState().state).not.toBeNull();
    });
    answer = attentionBody([vega]);
    await act(async () => {
      await h.queryClient.invalidateQueries();
    });
    await waitFor(() => {
      expect(seen.alerts).toBe(alertsOf(answer));
    });
    await settle();
    expect(sounds()).toEqual(["needs"]);
  });
});
