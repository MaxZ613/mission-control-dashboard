export {
  DEFAULT_NOTIFICATIONS,
  DEFAULT_SETTINGS,
  settingsSchema,
  THEME_SETTINGS,
  type NotificationSettings,
  type Settings,
} from "./schema";
export { SettingsThemeProvider } from "./SettingsThemeProvider";
export { createSettingsStore, migrateSettings, SETTINGS_KEY, useSettings, type SettingsState } from "./store";
