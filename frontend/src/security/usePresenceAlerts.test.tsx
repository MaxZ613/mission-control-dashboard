import { renderHook, waitFor } from "@testing-library/react";
import { act } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PresenceAlert } from "@/api/agents";
import { recordingNotifier, type Notifier, type ToastLog } from "@/alerts/notifier";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import {
  PRESENCE_TOAST_ID,
  presenceToastTitle,
  SEEN_KEY,
  TOAST_BODY,
  usePresenceAlerts,
} from "./usePresenceAlerts";

let log: ToastLog;
let notifier: Notifier;

const alert = (n: number, kind: PresenceAlert["kind"] = "enrolled"): PresenceAlert => ({
  alert_id: `00000000-0000-4000-8000-${n.toString(16).padStart(12, "0")}`,
  kind,
  raised_at: "2026-11-18T12:00:00.000Z",
});

beforeEach(() => {
  window.localStorage.clear();
  useSettings.setState({ ...DEFAULT_SETTINGS });
  log = { shown: [], click: () => undefined, permission: "granted" };
  notifier = recordingNotifier(log);
});

describe("Hello key alerts as toasts", () => {
  it("one toast per new alert, never the same alert twice, even after a restart", async () => {
    let alerts = [alert(1)];
    const fetch = vi.fn(() => Promise.resolve({ alerts }));
    const first = renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(log.shown[0]).toEqual({
      id: PRESENCE_TOAST_ID,
      title: "A Hello key was enrolled",
      body: TOAST_BODY,
    });
    alerts = [alert(1), alert(2, "changed")];
    await waitFor(() => {
      expect(log.shown).toHaveLength(2);
    });
    expect(log.shown[1]?.title).toBe("The Hello key changed outside the dashboard");
    first.unmount();
    renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 60)));
    expect(log.shown).toHaveLength(2);
  });

  it("several new alerts are one counted toast", () => {
    expect(presenceToastTitle([alert(1), alert(2, "removed")])).toBe("2 Hello key alerts");
    expect(presenceToastTitle([alert(3, "removed")])).toBe("The Hello key was removed");
    expect(presenceToastTitle([])).toBeNull();
  });

  it("nothing while notifications are off or not allowed, and those alerts still show later", async () => {
    const fetch = vi.fn(() => Promise.resolve({ alerts: [alert(1)] }));
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    const off = renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(fetch).not.toHaveBeenCalled();
    off.unmount();
    useSettings.setState({ notifications: DEFAULT_SETTINGS.notifications });
    log.permission = "denied";
    const denied = renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await waitFor(() => {
      expect(fetch).toHaveBeenCalled();
    });
    expect(log.shown).toHaveLength(0);
    denied.unmount();
    log.permission = "granted";
    renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
  });

  it("a failing collector or a broken memory never throws", async () => {
    window.localStorage.setItem(SEEN_KEY, "{not json");
    const fetch = vi
      .fn()
      .mockRejectedValueOnce(new Error("down"))
      .mockResolvedValue({ alerts: [alert(1)] });
    renderHook(() => {
      usePresenceAlerts({ notifier, fetch, pollMs: 20 });
    });
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(JSON.parse(window.localStorage.getItem(SEEN_KEY) ?? "[]")).toEqual([alert(1).alert_id]);
  });
});
