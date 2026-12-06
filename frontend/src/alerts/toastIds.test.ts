import { describe, expect, it } from "vitest";
import { PRESENCE_TOAST_ID } from "@/security/usePresenceAlerts";
import { TEST_ID } from "./NotificationsSettings";
import { REPLY_TOAST_ID } from "./replyNotice";
import { REQUEST_TOAST_ID } from "./requestToasts";
import { FIRST_ALERT_TOAST_ID, TOAST_IDS } from "./toastIds";
import { FOCUS_SUMMARY_TOAST_ID } from "./useAlertToasts";

/* 5.2 SF1: a click reports only the toast's id, so every fixed toast needs its own (the Hello key toast and the focus
 * summary both had 3: a click on the summary opened Settings). */

describe("the fixed toast ids", () => {
  it("are all different", () => {
    const ids = Object.values(TOAST_IDS);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("are whole numbers below the alert toasts' rolling range, so an alert never takes one", () => {
    for (const id of Object.values(TOAST_IDS)) {
      expect(Number.isInteger(id)).toBe(true);
      expect(id).toBeGreaterThan(0);
      expect(id).toBeLessThan(FIRST_ALERT_TOAST_ID);
    }
  });

  it("are the ones each toast is shown with (the Hello key toast and the focus summary no longer share one)", () => {
    const used = [TEST_ID, PRESENCE_TOAST_ID, REPLY_TOAST_ID, REQUEST_TOAST_ID, FOCUS_SUMMARY_TOAST_ID];
    expect(new Set(used).size).toBe(used.length);
    expect(FOCUS_SUMMARY_TOAST_ID).not.toBe(PRESENCE_TOAST_ID);
    expect(used.every((id) => (Object.values(TOAST_IDS) as number[]).includes(id))).toBe(true);
  });
});
