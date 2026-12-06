/*
 * 5.2 SF1: every fixed toast id in one table. A click on a toast reports only its id, and the click handler
 * (useAlertToasts) decides from that id what opens: two toasts sharing an id open the same place. The Hello key toast and
 * the focus summary both had 3, so a click on the focus summary opened Settings instead of the Agents page.
 *
 * Fixed ids are 1-999; an alert toast takes a rolling id from FIRST_ALERT_TOAST_ID up (the plugin's ids are i32).
 * Add a new fixed toast here, with its own number; the table's test checks that no two share one.
 */
export const TOAST_IDS = {
  /** Settings → Notifications' test toast: a click opens the Agents page, nothing highlighted */
  test: 1,
  /** B8c: an agent asked for a launch: a click opens the Agents page */
  launchRequest: 2,
  /** b9b F1: a Hello key alert: a click opens Settings → Launch & approvals */
  presence: 3,
  /** 5.2 RW: an agent's reply: a click only brings the window up */
  reply: 4,
  /** 5.2 FO: what focus held, when it ends: a click opens the Agents page */
  focusSummary: 5,
} as const;

/** The first id an alert toast may take (below it, the fixed ids above). */
export const FIRST_ALERT_TOAST_ID = 1000;
