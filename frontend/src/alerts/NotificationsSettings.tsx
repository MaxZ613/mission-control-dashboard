import { useEffect, useState } from "react";
import { useSettings, type NotificationSettings } from "@/settings";
import { Button, Card, Row, Toggle } from "@/ui";
import shellStyles from "@/shell/shell.module.css";
import { getNotifier, type Notifier } from "./notifier";
import { askPermission, readPermission, usePermission } from "./permission";
import { DeskSettings } from "./DeskSettings";
import { FOCUS_NOTE, FocusControl } from "./QuietControls";
import { useQuiet, useQuietChange } from "./quiet";
import { playChime, type SoundLevel } from "./sound";
import { TEST_BODY, TEST_TITLE } from "./text";
import { TOAST_IDS } from "./toastIds";
import type { SoundSettings } from "@/settings/schema";
import styles from "./alerts.module.css";

/*
 * A4: Settings → Notifications. On by default; one switch per kind; a test toast with fixed text. Saved through the app's
 * settings store like the other settings (`mc.settings.v1`). The OS permission is asked for only when the user turns
 * notifications on (or sends a test while it is not granted yet), never at start.
 */

const KINDS: {
  kind: Exclude<keyof NotificationSettings, "enabled" | "sound">;
  label: string;
  note: string;
}[] = [
  { kind: "approval", label: "Needs approval", note: "An agent waits for you to allow a tool" },
  { kind: "input", label: "Needs input", note: "An agent asks you something" },
  { kind: "failed", label: "Failed", note: "A run ended with an error" },
  { kind: "finished", label: "Finished, your turn", note: "An agent finished and the next move is yours" },
  { kind: "stuck", label: "May be stuck", note: "An agent stopped making progress, or keeps failing" },
  // B7: alert only (it never stops the run); the threshold is in Settings → Launch & approvals
  { kind: "cost", label: "Spending fast", note: "A launched run's cost rate is above your Launch threshold" },
  // B8c: a launch request (fixed text; nothing runs before your Hello approval on the Agents page)
  { kind: "request", label: "Launch requests", note: "An agent asked for a launch, waiting for your review" },
];

export const DENIED_TEXT =
  "Notifications are blocked for Mission Control, so no toast can show. Allow them in Windows Settings → System → " +
  "Notifications, then turn this switch off and on again.";
export const SENT_TEXT =
  "Test notification sent. Nothing showed? Check Windows notifications and Do not disturb.";
/** HC-app: a copy run from its build folder can show toasts, but Windows files them under PowerShell, not this app. */
export const BUILD_FOLDER_TEXT =
  "This copy runs from its build folder, so Windows shows its notifications as Windows PowerShell and clicking one " +
  "does not open Mission Control. The installed app's notifications carry its own name and open it.";

const ENABLED_ID = "setting-notifications";
const ENABLED_NOTE_ID = "setting-notifications-note";
export const TEST_ID = TOAST_IDS.test; // the test toast's id: a click on it opens the Agents page with nothing highlighted

export function NotificationsSettings({ notifier: given }: { notifier?: Notifier }) {
  const notifier = given ?? getNotifier();
  const prefs = useSettings((s) => s.notifications);
  const update = useSettings((s) => s.update);
  const permission = usePermission((s) => s.state);
  const [sent, setSent] = useState(false);
  const [buildFolder, setBuildFolder] = useState(false);
  useEffect(() => {
    void readPermission(notifier);
    let live = true;
    void notifier.identity().then((identity) => {
      if (live) setBuildFolder(identity === "build-folder");
    });
    return () => {
      live = false;
    };
  }, [notifier]);
  const change = (patch: Partial<NotificationSettings>) => {
    update({ notifications: { ...useSettings.getState().notifications, ...patch } });
  };
  const turn = async (enabled: boolean) => {
    change({ enabled });
    setSent(false);
    if (enabled && (await readPermission(notifier)) !== "granted") await askPermission(notifier);
  };
  const test = async () => {
    setSent(false);
    const state = permission === "granted" ? permission : await askPermission(notifier);
    if (state !== "granted") return;
    notifier.show({ id: TEST_ID, title: TEST_TITLE, body: TEST_BODY });
    setSent(true);
  };
  const denied = permission === "denied";
  return (
    <>
      <Card header={{ title: "Notifications" }} className={shellStyles["settings-card"] ?? ""}>
        <Row>
          <div>
            <label htmlFor={ENABLED_ID}>Agent notifications</label>
            <div id={ENABLED_NOTE_ID} className={shellStyles["row-note"]}>
              A Windows notification when an agent needs you, even while the app is minimized
            </div>
          </div>
          <Toggle
            id={ENABLED_ID}
            aria-describedby={ENABLED_NOTE_ID}
            label="Agent notifications"
            externalLabel
            checked={prefs.enabled}
            onCheckedChange={(checked) => {
              void turn(checked);
            }}
          />
        </Row>
        {KINDS.map(({ kind, label, note }) => {
          const id = `setting-notifications-${kind}`;
          return (
            <Row key={kind}>
              <div>
                <label htmlFor={id}>{label}</label>
                <div id={`${id}-note`} className={shellStyles["row-note"]}>
                  {note}
                </div>
              </div>
              <Toggle
                id={id}
                aria-describedby={`${id}-note`}
                label={label}
                externalLabel
                disabled={!prefs.enabled}
                checked={prefs.enabled && prefs[kind]}
                onCheckedChange={(checked) => {
                  change({ [kind]: checked });
                }}
              />
            </Row>
          );
        })}
        <Row>
          <span className={shellStyles["row-note"]}>
            {/* D9 P-18: labelled and plain */}
            Notifications show at most the project name (and none at semi or full privacy).
          </span>
          <Button
            onClick={() => {
              void test();
            }}
          >
            Send a test notification
          </Button>
        </Row>
        {denied && prefs.enabled && (
          <p role="alert" className={styles["note"]}>
            {DENIED_TEXT}
          </p>
        )}
        {sent && (
          <p role="status" className={styles["note"]}>
            {SENT_TEXT}
          </p>
        )}
        {buildFolder && <p className={styles["note"]}>{BUILD_FOLDER_TEXT}</p>}
        <SoundRows />
        <FocusRows />
      </Card>
      <DeskSettings />
    </>
  );
}

/* 5.2 FO: focus mode (the same switch as the Agents page header) and "hold everything". Both live in the collector's
 * quiet store (core/agents/quiet.py), never in this app's settings file: the desk's command tool changes the same state. */

export const HOLD_ALL_LABEL = "Hold everything while focusing";
export const HOLD_ALL_NOTE =
  "Needs-you sounds and pop-ups wait too (counted in a summary when focus ends; cost warnings still show)";
const HOLD_ALL_ID = "setting-focus-hold-all";

function FocusRows() {
  const { holdAll } = useQuiet();
  const { run, busy, problem } = useQuietChange();
  return (
    <>
      <Row>
        <div>
          <span>Focus mode</span>
          <div className={shellStyles["row-note"]}>{FOCUS_NOTE}</div>
        </div>
        <FocusControl place="settings" />
      </Row>
      <Row>
        <div>
          <label htmlFor={HOLD_ALL_ID}>{HOLD_ALL_LABEL}</label>
          <div id={`${HOLD_ALL_ID}-note`} className={shellStyles["row-note"]}>
            {HOLD_ALL_NOTE}
          </div>
        </div>
        <Toggle
          id={HOLD_ALL_ID}
          aria-describedby={`${HOLD_ALL_ID}-note`}
          label={HOLD_ALL_LABEL}
          externalLabel
          disabled={busy}
          checked={holdAll}
          onCheckedChange={(checked) => {
            void run({ focus_hold_all: checked });
          }}
        />
      </Row>
      {problem !== null && (
        <p role="alert" className={styles["note"]}>
          {problem}
        </p>
      )}
    </>
  );
}

/* 5.2 SA: the app's own chime, apart from the toasts above (its switches work with notifications off). */

const LEVELS: { level: SoundLevel; label: string; note: string }[] = [
  {
    level: "needs",
    label: "Sound when an agent needs you",
    note: "A short chime the app plays itself, so it is heard with Windows notifications off",
  },
  {
    level: "turn",
    label: "Sound when it is your turn",
    note: "A softer, lower chime; quiet while the Agents page is in front",
  },
];

export const NO_SOUND_TEXT = "No sound played: the volume is 0, or this copy has no audio it can use.";

function SoundRows() {
  const sound = useSettings((s) => s.notifications.sound);
  const update = useSettings((s) => s.update);
  const [silent, setSilent] = useState(false);
  const change = (patch: Partial<SoundSettings>) => {
    const current = useSettings.getState().notifications;
    update({ notifications: { ...current, sound: { ...current.sound, ...patch } } });
  };
  return (
    <>
      {LEVELS.map(({ level, label, note }) => {
        const id = `setting-sound-${level}`;
        return (
          <Row key={level}>
            <div>
              <label htmlFor={id}>{label}</label>
              <div id={`${id}-note`} className={shellStyles["row-note"]}>
                {note}
              </div>
            </div>
            <span className={styles["controls"]}>
              <Button
                aria-label={`Test sound: ${label}`}
                onClick={() => {
                  setSilent(!playChime(level, useSettings.getState().notifications.sound.volume));
                }}
              >
                Test sound
              </Button>
              <Toggle
                id={id}
                aria-describedby={`${id}-note`}
                label={label}
                externalLabel
                checked={sound[level]}
                onCheckedChange={(checked) => {
                  change({ [level]: checked });
                }}
              />
            </span>
          </Row>
        );
      })}
      <Row>
        <label htmlFor={VOLUME_ID}>Sound volume</label>
        <span className={styles["controls"]}>
          <input
            id={VOLUME_ID}
            type="range"
            min={0}
            max={100}
            step={10}
            value={sound.volume}
            aria-valuetext={`${String(sound.volume)}%`}
            className={styles["volume"]}
            onChange={(event) => {
              setSilent(false); // the old "no sound" no longer applies
              change({ volume: Number(event.currentTarget.value) });
            }}
          />
          <span className={styles["value"]} aria-hidden="true">
            {sound.volume}%
          </span>
        </span>
      </Row>
      {/* always mounted, so a screen reader announces the text when it appears (review finding 8) */}
      <div aria-live="polite" className={silent ? styles["note"] : undefined}>
        {silent ? NO_SOUND_TEXT : null}
      </div>
    </>
  );
}

const VOLUME_ID = "setting-sound-volume";
