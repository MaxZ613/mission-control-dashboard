import { describe, expect, it, vi } from "vitest";
import { DEFAULT_SETTINGS, DEFAULT_SOUND, settingsSchema } from "./schema";
import { createSettingsStore, migrateSettings, SETTINGS_KEY } from "./store";

function memoryStorage(initial: Record<string, string> = {}, fail: { get?: boolean; set?: boolean } = {}) {
  const items = new Map(Object.entries(initial));
  return {
    items,
    getItem: (key: string) => {
      if (fail.get === true) throw new Error("blocked");
      return items.get(key) ?? null;
    },
    setItem: (key: string, value: string) => {
      if (fail.set === true) throw new Error("full");
      items.set(key, value);
    },
    removeItem: (key: string) => {
      items.delete(key);
    },
  };
}

const persisted = (state: unknown, version = 1) => JSON.stringify({ state, version });
const saved = {
  theme: "light",
  accent: "violet",
  density: "compact",
  privacyAtLaunch: "semi",
  animateNumbers: false,
};

describe("settings defaults and schema", () => {
  it("defaults are dark, cyan, comfortable, privacy off at launch, numbers animated", () => {
    const state = createSettingsStore(memoryStorage()).getState();
    expect({
      theme: state.theme,
      accent: state.accent,
      density: state.density,
      privacyAtLaunch: state.privacyAtLaunch,
      animateNumbers: state.animateNumbers,
      notifications: state.notifications,
    }).toEqual(DEFAULT_SETTINGS);
    expect(state.notifications).toEqual({
      enabled: true,
      approval: true,
      input: true,
      failed: true,
      finished: true, // B4: on by default
      stuck: true,
      cost: true, // B7: on by default
      request: true, // B8c: on by default
      sound: { needs: true, turn: false, volume: 50 }, // 5.2 SA: needs you on at a moderate volume, your turn off
    });
    expect(state.privacy).toBe("off");
  });

  it("the schema takes every allowed value and nothing else", () => {
    expect(settingsSchema.safeParse(saved).success).toBe(true);
    for (const bad of [
      { ...saved, theme: "blue" },
      { ...saved, accent: "pink" },
      { ...saved, density: "huge" },
      { ...saved, privacyAtLaunch: "max" },
      { ...saved, animateNumbers: "yes" },
      { theme: "dark" },
    ])
      expect(settingsSchema.safeParse(bad).success).toBe(false);
  });
});

describe("persistence", () => {
  it("A4: settings saved before notifications existed load whole, with notifications on", () => {
    const state = createSettingsStore(memoryStorage({ [SETTINGS_KEY]: persisted(saved) })).getState();
    expect(state).toMatchObject(saved);
    expect(state.notifications).toEqual(DEFAULT_SETTINGS.notifications);
    const off = { enabled: false, approval: true, input: false, failed: true };
    const again = createSettingsStore(
      memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, notifications: off }) }),
    ).getState();
    // B4: a save from before B4 keeps its own switches and gets the two new kinds on (B7: and the cost kind)
    expect(again.notifications).toEqual({
      ...off,
      finished: true,
      stuck: true,
      cost: true,
      request: true,
      sound: DEFAULT_SOUND,
    });
    const b4 = { ...off, finished: false, stuck: true, cost: false, request: false, sound: DEFAULT_SOUND };
    const later = createSettingsStore(
      memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, notifications: b4 }) }),
    ).getState();
    expect(later.notifications).toEqual(b4);
    const odd = createSettingsStore(
      memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, notifications: { ...off, finished: "no" } }) }),
    ).getState();
    expect(odd.notifications).toEqual({
      ...off,
      finished: true,
      stuck: true,
      cost: true,
      request: true,
      sound: DEFAULT_SOUND,
    }); // a bad B4 switch is on, the rest kept
    // review R7: a bad notifications value falls back to the defaults alone; the user's other settings are kept
    for (const bad of [{ ...off, enabled: "no" }, { enabled: true }, null, "on"]) {
      const loaded = createSettingsStore(
        memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, notifications: bad }) }),
      ).getState();
      expect(loaded).toMatchObject(saved);
      expect(loaded.notifications).toEqual(DEFAULT_SETTINGS.notifications);
    }
  });

  it("5.2 SA: a save from before the chime gets the sound defaults, its own switches kept; each sound field falls back alone", () => {
    const before = { ...DEFAULT_SETTINGS.notifications, input: false, request: false } as Record<
      string,
      unknown
    >;
    delete before["sound"];
    const load = (notifications: unknown) =>
      createSettingsStore(
        memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, notifications }) }),
      ).getState();
    const old = load(before);
    expect(old).toMatchObject(saved);
    expect(old.notifications).toEqual({ ...before, sound: DEFAULT_SOUND });
    // a saved chime is kept as saved
    const mine = { needs: false, turn: true, volume: 80 };
    expect(load({ ...before, sound: mine }).notifications.sound).toEqual(mine);
    // one bad field falls back alone; the other sound fields and the toast switches are kept
    for (const [bad, expected] of [
      [
        { ...mine, volume: 101 },
        { ...mine, volume: 50 },
      ],
      [
        { ...mine, volume: -1 },
        { ...mine, volume: 50 },
      ],
      [
        { ...mine, volume: 33.5 },
        { ...mine, volume: 50 },
      ],
      [
        { ...mine, needs: "yes" },
        { ...mine, needs: true },
      ],
      [
        { ...mine, turn: 1 },
        { ...mine, turn: false },
      ],
      [{ volume: 20 }, { ...DEFAULT_SOUND, volume: 20 }],
    ] as const) {
      const loaded = load({ ...before, sound: bad }).notifications;
      expect(loaded.sound).toEqual(expected);
      expect(loaded.input).toBe(false);
    }
    for (const bad of [null, "loud", 7])
      expect(load({ ...before, sound: bad }).notifications.sound).toEqual(DEFAULT_SOUND);
  });

  it("saves each change to mc.settings.v1 (version 1) and a new store reads it back", () => {
    const storage = memoryStorage();
    const first = createSettingsStore(storage);
    first.getState().update({ theme: "light", accent: "violet", density: "compact", animateNumbers: false });
    first.getState().update({ privacyAtLaunch: "semi" });
    const stored = JSON.parse(storage.items.get(SETTINGS_KEY) ?? "{}") as { state: unknown; version: number };
    expect(stored.version).toBe(1);
    expect(stored.state).toEqual({ ...saved, notifications: DEFAULT_SETTINGS.notifications });

    const second = createSettingsStore(storage).getState();
    expect(second).toMatchObject(saved);
  });

  it("the current privacy level is NEVER persisted: a reload starts at privacy-at-launch", () => {
    const storage = memoryStorage();
    const first = createSettingsStore(storage);
    first.getState().setPrivacy("full");
    first.getState().cyclePrivacy(); // full → off
    first.getState().cyclePrivacy(); // off → semi
    first.getState().cyclePrivacy(); // semi → full
    expect(first.getState().privacy).toBe("full");
    expect(storage.items.get(SETTINGS_KEY)).not.toContain('privacy"');
    expect(
      Object.keys((JSON.parse(storage.items.get(SETTINGS_KEY) ?? "{}") as { state: object }).state),
    ).not.toContain("privacy");
    expect(createSettingsStore(storage).getState().privacy).toBe("off"); // reloaded: launch level is off

    first.getState().update({ privacyAtLaunch: "full" });
    expect(createSettingsStore(storage).getState().privacy).toBe("full"); // starts private when asked to
    // Changing the launch level does not change the level in force now.
    first.getState().setPrivacy("off");
    first.getState().update({ privacyAtLaunch: "semi" });
    expect(first.getState().privacy).toBe("off");
  });

  it("cyclePrivacy goes off → semi → full → off", () => {
    const store = createSettingsStore(memoryStorage());
    const seen = [1, 2, 3, 4].map(() => {
      store.getState().cyclePrivacy();
      return store.getState().privacy;
    });
    expect(seen).toEqual(["semi", "full", "off", "semi"]);
  });
});

describe("corrupt, unknown and unavailable storage", () => {
  it("not JSON → the defaults, reported once", () => {
    const report = vi.fn();
    const store = createSettingsStore(memoryStorage({ [SETTINGS_KEY]: "{oops" }), report);
    expect(store.getState()).toMatchObject(DEFAULT_SETTINGS);
    createSettingsStore(memoryStorage({ [SETTINGS_KEY]: "{oops" }), report);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report).toHaveBeenCalledWith(SETTINGS_KEY, expect.stringContaining("defaults"));
  });

  it("a wrong shape or unknown values → the defaults whole, never half applied, reported once", () => {
    const report = vi.fn();
    const store = createSettingsStore(
      memoryStorage({ [SETTINGS_KEY]: persisted({ ...saved, theme: "blue" }) }),
      report,
    );
    expect(store.getState()).toMatchObject(DEFAULT_SETTINGS);
    expect(store.getState().accent).toBe("cyan"); // the valid accent in the bad blob was not applied
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("an old version is migrated when valid, and replaced by the defaults when not", () => {
    const report = vi.fn();
    expect(
      createSettingsStore(memoryStorage({ [SETTINGS_KEY]: persisted(saved, 0) }), report).getState(),
    ).toMatchObject(saved);
    expect(report).not.toHaveBeenCalled();
    const junk = createSettingsStore(memoryStorage({ [SETTINGS_KEY]: persisted({ nope: 1 }, 0) }), report);
    expect(junk.getState()).toMatchObject(DEFAULT_SETTINGS);
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("migrateSettings checks the shape and returns null for junk", () => {
    expect(migrateSettings(saved)).toEqual({ ...saved, notifications: DEFAULT_SETTINGS.notifications });
    expect(migrateSettings(undefined)).toBeNull();
    expect(migrateSettings({ ...saved, theme: 3 })).toBeNull();
  });

  it("works when storage throws on read and write, or does not exist", () => {
    const report = vi.fn();
    const store = createSettingsStore(memoryStorage({}, { get: true, set: true }), report);
    store.getState().update({ theme: "light" });
    expect(store.getState().theme).toBe("light"); // in memory, just not remembered
    expect(report).toHaveBeenCalledTimes(1);
    const none = createSettingsStore(undefined);
    none.getState().update({ accent: "amber" });
    expect(none.getState().accent).toBe("amber");
  });
});
