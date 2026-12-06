import { z } from "zod";
import { ACCENTS, DENSITIES } from "@/theme/tokens";

export const THEME_SETTINGS = ["dark", "light", "system"] as const;

/**
 * 5.2 SA: the app's own chime (src/alerts/sound.ts), set in Settings → Notifications beside the toasts and apart from
 * them (it plays with Windows notifications off). Needs you on at a moderate volume, your turn off; each field falls
 * back alone, so a save from before SA, or one bad value, keeps the user's other switches.
 */
export const soundSettingsSchema = z.object({
  needs: z.boolean().catch(true),
  turn: z.boolean().catch(false),
  /** 0-100 (per cent of the chime's full loudness). */
  volume: z.number().int().min(0).max(100).catch(50),
});
export type SoundSettings = z.infer<typeof soundSettingsSchema>;
export const DEFAULT_SOUND: SoundSettings = { needs: true, turn: false, volume: 50 };

/** A4: Settings → Notifications. On by default (the user approved agent notifications), every kind on. */
export const notificationSettingsSchema = z.object({
  enabled: z.boolean(),
  approval: z.boolean(),
  input: z.boolean(),
  failed: z.boolean(),
  /** B4 (on by default, the user's answer): a save from before B4 has neither, and gets them on, its other switches kept. */
  finished: z.boolean().catch(true),
  stuck: z.boolean().catch(true),
  /** B7: the cost-rate alert of a launched run (on by default; a save from before B7 gets it on). */
  cost: z.boolean().catch(true),
  /** B8c: an agent asked for a launch (fixed text, at most one toast per 5 minutes; a save from before B8c gets it on). */
  request: z.boolean().catch(true),
  /** 5.2 SA: the chime (a save from before SA has none, and gets the defaults, its other switches kept). */
  sound: soundSettingsSchema.catch(DEFAULT_SOUND),
});
export type NotificationSettings = z.infer<typeof notificationSettingsSchema>;
export const DEFAULT_NOTIFICATIONS: NotificationSettings = {
  enabled: true,
  approval: true,
  input: true,
  failed: true,
  finished: true,
  stuck: true,
  cost: true,
  request: true,
  sound: DEFAULT_SOUND,
};

/** The persisted settings (`mc.settings.v1`). The current privacy level is deliberately not here. */
export const settingsSchema = z.object({
  theme: z.enum(THEME_SETTINGS),
  accent: z.enum(ACCENTS),
  density: z.enum(DENSITIES),
  privacyAtLaunch: z.enum(["off", "semi", "full"]),
  animateNumbers: z.boolean(),
  /** A4. Settings saved before it have no `notifications`: they load with the defaults, the rest kept (no version bump). */
  // a save from before A4 has none, and a bad value falls back alone: neither resets the user's other settings
  notifications: notificationSettingsSchema.catch(DEFAULT_NOTIFICATIONS),
});

export type Settings = z.infer<typeof settingsSchema>;

export const DEFAULT_SETTINGS: Settings = {
  theme: "dark",
  accent: "cyan",
  density: "comfortable",
  privacyAtLaunch: "off",
  animateNumbers: true,
  notifications: DEFAULT_NOTIFICATIONS,
};
