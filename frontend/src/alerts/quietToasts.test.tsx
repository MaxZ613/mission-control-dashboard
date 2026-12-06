import { useEffect } from "react";
import { act, waitFor } from "@testing-library/react";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentsAttention, Alert, SnoozedItem } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, alertFor, attentionBody, attentionItem, signedJson, yourTurnItem } from "@/test/agents";
import { fakeAudio, type FakeAudio } from "@/test/fakeAudio";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { recordingNotifier, type Notifier, type ToastLog } from "./notifier";
import { usePermission } from "./permission";
import { FocusLedger, summaryText } from "./quiet";
import { AlertScheduler } from "./scheduler";
import { setAudioFactory, SOUND_COOLDOWN_MS } from "./sound";
import { FOCUS_SUMMARY_TOAST_ID, useAlertToasts, type AlertToastsOptions } from "./useAlertToasts";

/* 5.2 SN and FO through the alert hook: what focus holds (toasts and chimes), the summary when it ends, and the one
 * chime when a snoozed row wakes. MSW serves the signed attention answers; the notifier records; the audio is fake. */

const clock = { t: 1_800_000_000_000 };
const iso = (ms: number) => new Date(ms).toISOString();
const step = () => {
  clock.t += SOUND_COOLDOWN_MS + 1; // past the chime's cool-down and the toasts' grouping window
};

const vega = attentionItem({ run_id: "r-vega", project: "Vega", reason: "waiting_approval" });
const lyra = attentionItem({ run_id: "r-lyra", project: "Lyra", reason: "waiting_input" });
const doneAlert = (runId: string): Alert => ({
  alert_id: `a-${runId}`,
  run_id: runId,
  kind: "finished",
  raised_at: "2026-11-16T11:55:00.000Z",
  project: "Lyra",
  actions: [],
});

let answer: AgentsAttention = attentionBody([]);
let log: ToastLog;
let notifier: Notifier;
let audio: FakeAudio;
const seen: { body: string | null } = { body: null };

/** A body as text with its keys sorted (the parsed answer's key order is the schema's, not the fixture's). */
function canon(value: unknown): string {
  return JSON.stringify(value, (_key, v: unknown) =>
    v !== null && typeof v === "object" && !Array.isArray(v)
      ? Object.fromEntries(
          Object.entries(v as Record<string, unknown>).sort(([a], [b]) => a.localeCompare(b)),
        )
      : v,
  );
}

function Harness(props: AlertToastsOptions) {
  const data = useSource("agents-attention").data;
  useAlertToasts(props);
  useEffect(() => {
    seen.body = data === null ? null : canon(data);
  }, [data]);
  return null;
}

function mount(agentsVisible = false, openSettings?: AlertToastsOptions["openSettings"]) {
  const props: AlertToastsOptions = {
    agentsVisible,
    openAgents: vi.fn(),
    ...(openSettings === undefined ? {} : { openSettings }),
    notifier,
    scheduler: new AlertScheduler(window.localStorage),
    ledger: new FocusLedger(window.localStorage),
    now: () => clock.t,
  };
  const harness = { ...renderWithData(<Harness {...props} />), openAgents: props.openAgents };
  const refetch = async (next: AgentsAttention) => {
    await waitFor(() => {
      expect(seen.body).not.toBeNull();
    });
    answer = next;
    await act(async () => {
      await harness.queryClient.invalidateQueries();
    });
    await waitFor(() => {
      expect(seen.body).toBe(canon(next));
    });
  };
  const started = async () => {
    await waitFor(() => {
      expect(usePermission.getState().state).not.toBeNull();
    });
    await refetch(answer);
  };
  return { ...harness, refetch, started };
}

/** An answer with focus on (a period that started a second ago and ends in an hour) or off. */
function body(
  items: Parameters<typeof attentionBody>[0],
  extra: Partial<AgentsAttention> = {},
  focus: "on" | "off" = "off",
): AgentsAttention {
  return attentionBody(items, {
    generated_at: iso(clock.t),
    ...(focus === "on" ? { hold: { since: iso(1_799_999_999_000), until: iso(clock.t + 3_600_000) } } : {}),
    ...extra,
  });
}

function finished(runIds: string[], focus: "on" | "off" = "off", extra: Partial<AgentsAttention> = {}) {
  return body(
    [],
    {
      your_turn: runIds.map((run_id) => yourTurnItem({ run_id })),
      alerts: runIds.map(doneAlert),
      ...extra,
    },
    focus,
  );
}

const titles = () => log.shown.map((t) => t.title);
const sounds = () => audio.chimes.map((notes) => (notes.length === 2 ? "needs" : "turn"));
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));
const setSound = (turn: boolean) => {
  act(() => {
    const current = useSettings.getState().notifications;
    useSettings.setState({ notifications: { ...current, sound: { ...current.sound, turn } } });
  });
};

beforeEach(() => {
  seen.body = null;
  clock.t = 1_800_000_000_000;
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  usePermission.setState({ state: null });
  answer = attentionBody([]);
  log = { shown: [], click: () => undefined, permission: "granted" };
  notifier = recordingNotifier(log);
  audio = fakeAudio();
  setAudioFactory(audio.factory);
  vi.spyOn(document, "hasFocus").mockImplementation(() => false);
  server.use(http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)));
});
afterEach(() => {
  setAudioFactory(undefined);
  vi.restoreAllMocks();
});

describe("focus mode (FO) in the alert hook", () => {
  it("holds a your-turn toast and chime, never a needs-you one, and sums up what it held when it ends", async () => {
    setSound(true);
    answer = body([], {}, "on");
    const h = mount();
    await h.started();
    step();
    await h.refetch(finished(["r-done"], "on"));
    await settle();
    expect(titles()).toEqual([]); // the your-turn toast is held
    expect(sounds()).toEqual([]); // and its chime
    step();
    await h.refetch(
      finished(["r-done"], "on", { items: [vega], alerts: [doneAlert("r-done"), alertFor(vega)] }),
    );
    expect(titles()).toEqual(["Vega needs approval"]); // needs you still toasts
    expect(sounds()).toEqual(["needs"]); // and chimes
    step();
    await h.refetch(finished(["r-done", "r-two"], "on"));
    step();
    await h.refetch(finished(["r-done", "r-two"], "off")); // focus ends: one quiet summary, no chime
    await waitFor(() => {
      expect(titles()).toEqual(["Vega needs approval", "While you focused: 2 your turn"]);
    });
    expect(log.shown.at(-1)?.id).toBe(FOCUS_SUMMARY_TOAST_ID);
    expect(sounds()).toEqual(["needs"]);
    step();
    await h.refetch(finished(["r-done", "r-two", "r-three"], "off")); // after focus: a your-turn toast again
    await waitFor(() => {
      expect(titles().at(-1)).toBe("Lyra finished");
    });
  });

  it("a click on the focus summary opens the Agents page, never Settings (5.2 SF1: it shared the Hello key toast's id)", async () => {
    answer = body([], {}, "on");
    const openSettings = vi.fn();
    const h = mount(false, openSettings);
    await h.started();
    step();
    await h.refetch(finished(["r-done"], "on"));
    step();
    await h.refetch(finished(["r-done"], "off"));
    await waitFor(() => {
      expect(titles()).toEqual(["While you focused: 1 your turn"]);
    });
    const shown = log.shown.at(-1);
    expect(shown?.id).toBe(FOCUS_SUMMARY_TOAST_ID);
    act(() => {
      log.click(shown?.id ?? null);
    });
    expect(h.openAgents).toHaveBeenCalledTimes(1);
    expect(openSettings).not.toHaveBeenCalled();
  });

  it("with hold everything, a needs-you toast and chime wait too, and the summary counts them", async () => {
    answer = body([], { hold_all: true }, "on");
    const h = mount();
    await h.started();
    step();
    await h.refetch(body([vega, lyra], { hold_all: true }, "on"));
    await settle();
    expect(titles()).toEqual([]);
    expect(sounds()).toEqual([]);
    step();
    await h.refetch(body([vega, lyra], { hold_all: true }, "off"));
    await waitFor(() => {
      expect(titles()).toEqual([summaryText({ needs: 2, turn: 0 })]);
    });
    expect(sounds()).toEqual([]);
  });

  it("hold everything never holds a cost warning: it is about money", async () => {
    const cost: Alert = { ...doneAlert("r-cost"), alert_id: "a-cost", kind: "cost", project: "Orion" };
    answer = body([], { hold_all: true }, "on");
    const h = mount();
    await h.started();
    step();
    await h.refetch(body([vega], { hold_all: true, alerts: [alertFor(vega), cost] }, "on"));
    await waitFor(() => {
      expect(titles()).toHaveLength(1); // the cost toast shows; the approval waits
    });
    expect(titles()[0]).toMatch(/Orion/);
  });

  it("what rises while the user is looking at the Agents page is not counted: they saw it", async () => {
    vi.spyOn(document, "hasFocus").mockImplementation(() => true);
    answer = body([], {}, "on");
    const h = mount(true);
    await h.started();
    step();
    await h.refetch(finished(["r-done"], "on"));
    step();
    await h.refetch(finished(["r-done"], "off"));
    await settle();
    expect(titles()).toEqual([]); // no summary of something seen
  });

  it("a focus that held nothing ends with no summary", async () => {
    answer = body([], {}, "on");
    const h = mount();
    await h.started();
    step();
    await h.refetch(body([vega], {}, "on"));
    step();
    await h.refetch(body([vega], {}, "off"));
    await settle();
    expect(titles()).toEqual(["Vega needs approval"]);
  });

  it("the count survives a reload in the middle, and the summary shows after a restart that missed the end", async () => {
    answer = body([], {}, "on");
    const first = mount();
    await first.started();
    step();
    await first.refetch(finished(["r-done"], "on"));
    await settle();
    first.unmount();
    seen.body = null;
    answer = finished(["r-done"], "off"); // focus ended while the app was closed
    const second = mount();
    await second.started();
    await waitFor(() => {
      expect(titles()).toEqual(["While you focused: 1 your turn"]);
    });
  });

  it("a focus that ran out by the clock is off even before the next answer says so", async () => {
    answer = body([], {}, "on");
    const h = mount();
    await h.started();
    clock.t += 3_600_000; // the hour is over; the answer still carries the old focus
    await h.refetch({ ...finished(["r-done"]), hold: answer.hold });
    await waitFor(() => {
      expect(titles()).toContain("Lyra finished");
    });
  });
});

describe("snooze (SN) in the alert hook", () => {
  const snoozedItem = (runId: string, until: number, level: "needs" | "turn" = "needs"): SnoozedItem => ({
    run_id: runId,
    group_key: runId,
    kind: "claude-code",
    model: null,
    project: "Vega",
    project_masked: false,
    project_hash: null,
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    level,
    snoozed_at: iso(clock.t - 60_000),
    until: iso(until),
  });

  it("at its wake time a row that still needs you chimes once, with no second toast", async () => {
    answer = body([vega]);
    const h = mount();
    await h.started(); // vega was there at start: handled, no chime
    step();
    const wakeAt = clock.t + 900_000;
    await h.refetch(body([], { alerts: [], snoozed: [snoozedItem("r-vega", wakeAt)] }));
    await settle();
    expect(sounds()).toEqual([]);
    clock.t = wakeAt + 500;
    await h.refetch(body([vega], { woke: ["r-vega"] })); // back on its list, the alert already handled
    await waitFor(() => {
      expect(sounds()).toEqual(["needs"]);
    });
    expect(titles()).toEqual(["An agent needs you"]); // no second toast: only the start-up summary
    step();
    await h.refetch(body([vega], { woke: ["r-vega"] })); // still listed as woken (until the next write)
    await settle();
    expect(sounds()).toEqual(["needs"]); // once
  });

  it("a snoozed row that resolved meanwhile wakes silently", async () => {
    answer = body([vega]);
    const h = mount();
    await h.started();
    step();
    const wakeAt = clock.t + 900_000;
    await h.refetch(body([], { alerts: [], snoozed: [snoozedItem("r-vega", wakeAt)] }));
    step();
    await h.refetch(body([])); // answered elsewhere: it left the snoozed list before its time, on no list
    clock.t = wakeAt + 500;
    await h.refetch(body([], { generated_at: iso(clock.t + 1) }));
    await settle();
    expect(sounds()).toEqual([]);
  });

  it("Wake now (the snooze undone before its time) brings the row back without a chime", async () => {
    answer = body([vega]);
    const h = mount();
    await h.started();
    step();
    await h.refetch(body([], { alerts: [], snoozed: [snoozedItem("r-vega", clock.t + 900_000)] }));
    step();
    await h.refetch(body([vega]));
    await settle();
    expect(sounds()).toEqual([]);
  });

  it("a your-turn row that wakes during focus is held, and counted in the summary", async () => {
    setSound(true);
    answer = finished(["r-done"], "on");
    const h = mount();
    await h.started();
    step();
    const wakeAt = clock.t + 900_000;
    await h.refetch(body([], { alerts: [], snoozed: [snoozedItem("r-done", wakeAt, "turn")] }, "on"));
    clock.t = wakeAt + 500;
    await h.refetch(finished(["r-done"], "on", { woke: ["r-done"] }));
    await settle();
    expect(sounds()).toEqual([]);
    step();
    await h.refetch(finished(["r-done"], "off"));
    await waitFor(() => {
      expect(titles()).toEqual(["While you focused: 1 your turn"]);
    });
  });
});
