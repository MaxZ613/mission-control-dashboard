import { useEffect, useRef, useState, type ReactNode } from "react";
import { useSource } from "@/api/useSource";
import { readValue, rememberValue } from "@/lib/remembered";
import { useSettings } from "@/settings";
import { arrowChoice } from "@/ui/arrowSelect";
import { SETTINGS_TAB_NAMES, SETTINGS_TABS, type SettingsTab } from "./settingsLink";
import { useMediaQuery } from "./useMediaQuery";
import { NotificationsSettings } from "@/alerts/NotificationsSettings";
import { AgentsData } from "./AgentsData";
import { SecuritySettings } from "@/security/SecuritySettings"; // B1: Settings → Security
import { LaunchSettings } from "./LaunchSettings";
import { maskName } from "@/widgets/privacy";
import { useResolvedTheme } from "@/theme/theme";
import { ACCENTS, accentColors, DENSITIES, type AccentName, type DensityName } from "@/theme/tokens";
import { Card, Row, Segmented, StatusPill, SwatchGroup, Toggle, type StatusTone } from "@/ui";
import styles from "./shell.module.css";
import { cacheHealth, SOURCE_INFO, type SourceHealth } from "./sources";

const THEMES = [
  { value: "dark", label: "Dark" },
  { value: "light", label: "Light" },
  { value: "system", label: "System" },
] as const;

const DENSITY_OPTIONS = DENSITIES.map((value) => ({
  value,
  label: value === "comfortable" ? "Comfortable" : "Compact",
})) satisfies { value: DensityName; label: string }[];

const PRIVACY_OPTIONS = [
  { value: "off", label: "Off" },
  { value: "semi", label: "Semi" },
  { value: "full", label: "Full" },
] as const;

const HEALTH_TEXT: Record<SourceHealth, { tone: StatusTone; text: string }> = {
  ok: { tone: "ok", text: "Live" },
  stale: { tone: "warn", text: "Stale" },
  unavailable: { tone: "bad", text: "Unavailable" },
  unknown: { tone: "muted", text: "Waiting" },
};

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card header={{ title }} className={styles["settings-card"] ?? ""}>
      {children}
    </Card>
  );
}

function Appearance() {
  const { theme, accent, density, update } = useSettings();
  const resolved = useResolvedTheme();
  const swatches = ACCENTS.map((value) => ({
    value,
    label: value.charAt(0).toUpperCase() + value.slice(1),
    color: accentColors[resolved][value].accent,
  }));
  return (
    <Section title="Appearance">
      <Row>
        <span>Theme</span>
        <Segmented
          label="Theme"
          options={THEMES}
          value={theme}
          onValueChange={(next) => {
            update({ theme: next });
          }}
        />
      </Row>
      <Row>
        <span>Accent</span>
        <SwatchGroup
          label="Accent"
          options={swatches}
          value={accent}
          onValueChange={(next: AccentName) => {
            update({ accent: next });
          }}
        />
      </Row>
      <Row>
        <span>Density</span>
        <Segmented
          label="Density"
          options={DENSITY_OPTIONS}
          value={density}
          onValueChange={(next) => {
            update({ density: next });
          }}
        />
      </Row>
    </Section>
  );
}

const ANIMATIONS_ID = "setting-animations";
const ANIMATIONS_NOTE_ID = "setting-animations-note";

function PrivacyAndStartup() {
  const { privacyAtLaunch, animateNumbers, update } = useSettings();
  return (
    <Section title="Privacy and startup">
      <Row>
        <span>Privacy at launch</span>
        <Segmented
          label="Privacy at launch"
          options={PRIVACY_OPTIONS}
          value={privacyAtLaunch}
          onValueChange={(next) => {
            update({ privacyAtLaunch: next });
          }}
        />
      </Row>
      <Row>
        <div>
          <label htmlFor={ANIMATIONS_ID}>Animations</label>
          <div id={ANIMATIONS_NOTE_ID} className={styles["row-note"]}>
            Numbers glide, charts draw and the news ticker scrolls
          </div>
        </div>
        <Toggle
          id={ANIMATIONS_ID}
          aria-describedby={ANIMATIONS_NOTE_ID}
          label="Animations"
          externalLabel
          checked={animateNumbers}
          onCheckedChange={(checked) => {
            update({ animateNumbers: checked });
          }}
        />
      </Row>
    </Section>
  );
}

/** Read-only in stage 1: the backend cannot turn a source off, so the mockup's switches are a status dot instead. */
function DataSources() {
  const health = useSource("health");
  const privacy = useSettings((s) => s.privacy);
  return (
    <Section title="Data sources">
      <ul className={styles["sources"]}>
        {SOURCE_INFO.map((info) => {
          const state = cacheHealth(health.data?.caches[info.key]);
          const { tone, text } = HEALTH_TEXT[state];
          return (
            <li key={info.key} className={styles["source"]}>
              <div>
                <div>{info.name}</div>
                <div className={styles["row-note"]}>
                  {info.private ? maskName(info.detail, privacy) : info.detail}
                </div>
              </div>
              <span className={`mono ${styles["interval"] ?? ""}`}>{info.interval}</span>
              <StatusPill tone={tone}>{text}</StatusPill>
            </li>
          );
        })}
      </ul>
    </Section>
  );
}

/** s4-ui: where the last-used tab is remembered (per viewer). */
export const SETTINGS_TAB_KEY = "mc.settings.tab.v1";
/** Below this width the tab list is a dropdown above the panel. */
export const NARROW_SETTINGS = "(max-width: 767px)";

const tabId = (tab: SettingsTab) => `settings-tab-${tab}`;
const panelId = (tab: SettingsTab) => `settings-panel-${tab}`;

/** What each tab holds. Security sits with Launch: a launch, a request and a hand-edited setting are all approved
 * with the Hello key it manages. */
function TabContent({ tab, active }: { tab: SettingsTab; active: boolean }) {
  switch (tab) {
    case "general":
      return (
        <>
          <Appearance />
          <PrivacyAndStartup />
        </>
      );
    case "sources":
      return <DataSources />;
    case "agents":
      return <AgentsData />;
    case "notifications":
      return <NotificationsSettings />;
    case "launch":
      return (
        <>
          <SecuritySettings active={active} />
          <LaunchSettings active={active} />
        </>
      );
  }
}

/**
 * s4-ui: Settings in tabs on the left (the WAI-ARIA tabs pattern, vertical: one tab stop, the arrow keys, Home and End
 * move and choose). Every panel stays mounted and the inactive ones are `hidden` (Draft 2 M7), so what was typed in a
 * panel survives a switch. The last-used tab is remembered per viewer; `tab` (a deep link: "Settings → Launch &
 * approvals") opens that one and moves the focus to it. Below 768 px the tabs are a dropdown above the panel.
 */
export function SettingsView({ tab: requested }: { tab?: SettingsTab | undefined } = {}) {
  const narrow = useMediaQuery(NARROW_SETTINGS);
  const [active, setActive] = useState<SettingsTab>(
    () => requested ?? readValue(SETTINGS_TAB_KEY, SETTINGS_TABS) ?? "general",
  );
  const [linked, setLinked] = useState(requested);
  if (requested !== linked) {
    // (React's "adjust state when a prop changes") a new deep link while Settings is open
    setLinked(requested);
    if (requested !== undefined) setActive(requested);
  }
  const tabs = useRef<HTMLDivElement>(null);
  const pick = useRef<HTMLSelectElement>(null);
  useEffect(() => {
    rememberValue(SETTINGS_TAB_KEY, active);
  }, [active]);
  useEffect(() => {
    if (requested === undefined) return;
    // the chosen tab; on a narrow window (no tab list) the Section dropdown (review R2: never <body>)
    (tabs.current?.querySelector<HTMLElement>('[aria-selected="true"]') ?? pick.current)?.focus();
  }, [requested]);
  const choose = (tab: SettingsTab, focus: boolean) => {
    setActive(tab);
    if (focus) document.getElementById(tabId(tab))?.focus();
  };
  return (
    <div className={styles["settings"]}>
      <header className={styles["header"]}>
        <div className={styles["heading"]}>
          <h1 className={styles["title"]}>Settings</h1>
          <p className={styles["hint"]}>Saved on this device</p>
        </div>
      </header>
      <div className={styles["settings-tabs"]}>
        {narrow ? (
          <label className={styles["settings-pick"]}>
            Section
            <select
              ref={pick}
              value={active}
              onChange={(event) => {
                const next = SETTINGS_TABS.find((t) => t === event.target.value);
                if (next !== undefined) setActive(next);
              }}
            >
              {SETTINGS_TABS.map((tab) => (
                <option key={tab} value={tab}>
                  {SETTINGS_TAB_NAMES[tab]}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <div
            ref={tabs}
            role="tablist"
            aria-orientation="vertical"
            aria-label="Settings sections"
            className={styles["settings-tablist"]}
          >
            {SETTINGS_TABS.map((tab, index) => (
              <button
                key={tab}
                type="button"
                role="tab"
                id={tabId(tab)}
                aria-selected={tab === active}
                aria-controls={panelId(tab)}
                tabIndex={tab === active ? 0 : -1}
                className={styles["settings-tab"]}
                onClick={() => {
                  choose(tab, false);
                }}
                onKeyDown={(event) => {
                  const next = arrowChoice(event, index, SETTINGS_TABS);
                  if (next === undefined) return;
                  event.preventDefault();
                  choose(next, true);
                }}
              >
                {SETTINGS_TAB_NAMES[tab]}
              </button>
            ))}
          </div>
        )}
        <div className={styles["settings-grid"]}>
          {SETTINGS_TABS.map((tab) => (
            <div
              key={tab}
              id={panelId(tab)}
              className={styles["settings-panel"]}
              hidden={tab !== active}
              {...(narrow
                ? { role: "group", "aria-label": SETTINGS_TAB_NAMES[tab] }
                : { role: "tabpanel", "aria-labelledby": tabId(tab) })}
              // a panel with no control of its own takes the focus itself (APG tabs), so Tab from the tab reaches it
              tabIndex={tab === "sources" ? 0 : undefined}
            >
              <TabContent tab={tab} active={tab === active} />
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
