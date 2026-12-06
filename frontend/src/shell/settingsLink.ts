import { createContext, useContext } from "react";

/*
 * s4-ui (Draft 2 H3): Settings has tabs, and a line elsewhere in the app can open one ("approve them in Settings →
 * Launch & approvals"). The shell provides the opener; without one (a test, the grid's widgets) the line stays text.
 */

export const SETTINGS_TABS = ["general", "sources", "agents", "notifications", "launch"] as const;
export type SettingsTab = (typeof SETTINGS_TABS)[number];

/** Each tab's name, as the tab list and the "Settings → ..." lines say it. */
export const SETTINGS_TAB_NAMES: Record<SettingsTab, string> = {
  general: "General",
  sources: "Data sources",
  agents: "Agents",
  notifications: "Notifications",
  launch: "Launch & approvals",
};

/** "Settings → Launch & approvals". */
export const settingsPath = (tab: SettingsTab): string => `Settings → ${SETTINGS_TAB_NAMES[tab]}`;

export const OpenSettingsContext = createContext<((tab: SettingsTab) => void) | null>(null);

export const useOpenSettings = (): ((tab: SettingsTab) => void) | null => useContext(OpenSettingsContext);
