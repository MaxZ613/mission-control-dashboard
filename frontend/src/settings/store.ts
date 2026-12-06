import { create } from "zustand";
import { persist, type PersistStorage } from "zustand/middleware";
import { defaultReport, reportOnce, type Reporter } from "@/api/client";
import { nextPrivacy, type PrivacyLevel } from "@/widgets/privacy";
import { DEFAULT_SETTINGS, settingsSchema, type Settings } from "./schema";

export const SETTINGS_KEY = "mc.settings.v1";
const SETTINGS_VERSION = 1;

export interface SettingsState extends Settings {
  /** The level in force now. Never persisted: it starts at `privacyAtLaunch`, so a reload cannot reveal a private screen. */
  privacy: PrivacyLevel;
  update: (patch: Partial<Settings>) => void;
  setPrivacy: (level: PrivacyLevel) => void;
  cyclePrivacy: () => void;
}

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function defaultStorage(): StorageLike | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

/** Zustand's persisted value is `{ state, version }`; this reads and writes it with every failure turned into "nothing saved". */
function safeStorage(storage: StorageLike | undefined, report: Reporter): PersistStorage<Settings> {
  return {
    getItem: (name) => {
      try {
        const raw = storage?.getItem(name) ?? null;
        return raw === null ? null : (JSON.parse(raw) as { state: Settings; version: number });
      } catch {
        reportOnce(SETTINGS_KEY, "unreadable; the defaults are used", report);
        return null;
      }
    },
    setItem: (name, value) => {
      try {
        storage?.setItem(name, JSON.stringify(value));
      } catch {
        /* full or blocked storage: the setting just is not remembered */
      }
    },
    removeItem: (name) => {
      try {
        storage?.removeItem(name);
      } catch {
        /* nothing to remove */
      }
    },
  };
}

/**
 * Migrates saved settings to the current version. Stage 1 has a single version, so this only validates; a
 * later version takes the saved version too and adds its upgrade steps here, before the check.
 */
export function migrateSettings(persisted: unknown): Settings | null {
  const parsed = settingsSchema.safeParse(persisted);
  return parsed.success ? parsed.data : null;
}

/** A settings store on `storage` (the app's is on `localStorage`). Corrupt or unknown saved data gives the defaults. */
export function createSettingsStore(
  storage: StorageLike | undefined = defaultStorage(),
  report: Reporter = defaultReport,
) {
  return create<SettingsState>()(
    persist(
      (set, get) => ({
        ...DEFAULT_SETTINGS,
        privacy: DEFAULT_SETTINGS.privacyAtLaunch,
        update: (patch) => {
          set(patch);
        },
        setPrivacy: (privacy) => {
          set({ privacy });
        },
        cyclePrivacy: () => {
          set({ privacy: nextPrivacy(get().privacy) });
        },
      }),
      {
        name: SETTINGS_KEY,
        version: SETTINGS_VERSION,
        storage: safeStorage(storage, report),
        partialize: ({ theme, accent, density, privacyAtLaunch, animateNumbers, notifications }) => ({
          theme,
          accent,
          density,
          privacyAtLaunch,
          animateNumbers,
          notifications,
        }),
        // A saved value with a wrong shape is dropped whole (defaults), never half-applied.
        migrate: (persisted) => {
          const migrated = migrateSettings(persisted);
          if (migrated === null) reportOnce(SETTINGS_KEY, "unexpected shape; the defaults are used", report);
          return migrated ?? DEFAULT_SETTINGS;
        },
        merge: (persisted, current) => {
          const parsed = settingsSchema.safeParse(persisted);
          if (!parsed.success) {
            if (persisted !== undefined)
              reportOnce(SETTINGS_KEY, "unexpected shape; the defaults are used", report);
            return { ...current, privacy: current.privacyAtLaunch };
          }
          return { ...current, ...parsed.data, privacy: parsed.data.privacyAtLaunch };
        },
      },
    ),
  );
}

export const useSettings = createSettingsStore();
