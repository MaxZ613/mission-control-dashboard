import { afterEach, describe, expect, it } from "vitest";
import { DEFAULT_SOUND } from "@/settings/schema";
import { fakeAudio } from "@/test/fakeAudio";
import {
  CHIMES,
  EMPTY_SOUND_STATE,
  MAX_GAIN,
  NO_RISES,
  peakGain,
  planSound,
  playChime,
  risesOf,
  setAudioFactory,
  SOUND_COOLDOWN_MS,
  unlockOnGesture,
  WAKE_DEADLINE_MS,
  type SoundState,
} from "./sound";

/* 5.2 SA: the chime's rules (pure) and its tones, against a fake audio context: no test makes a real sound. */

afterEach(() => {
  setAudioFactory(undefined);
});

const T = 1_800_000_000_000;
const on = { ...DEFAULT_SOUND, turn: true };
const away = { looking: false };

describe("which rises sound (planSound)", () => {
  it("a needs-you rise plays the needs chime; nothing rose plays nothing", () => {
    expect(planSound(EMPTY_SOUND_STATE, { needs: 1, turn: 0 }, T, DEFAULT_SOUND, away).play).toBe("needs");
    expect(planSound(EMPTY_SOUND_STATE, NO_RISES, T, on, away)).toEqual({
      play: null,
      state: EMPTY_SOUND_STATE,
    });
  });

  it("your turn is off by default, and plays its own chime when switched on", () => {
    expect(planSound(EMPTY_SOUND_STATE, { needs: 0, turn: 2 }, T, DEFAULT_SOUND, away).play).toBeNull();
    expect(planSound(EMPTY_SOUND_STATE, { needs: 0, turn: 2 }, T, on, away).play).toBe("turn");
  });

  it("both rising together give one sound, the needs-you one", () => {
    expect(planSound(EMPTY_SOUND_STATE, { needs: 3, turn: 2 }, T, on, away).play).toBe("needs");
    // with needs you off, the your-turn chime still plays
    expect(planSound(EMPTY_SOUND_STATE, { needs: 3, turn: 2 }, T, { ...on, needs: false }, away).play).toBe(
      "turn",
    );
  });

  it("each level's switch silences it, and volume 0 silences both", () => {
    expect(
      planSound(EMPTY_SOUND_STATE, { needs: 1, turn: 0 }, T, { ...on, needs: false }, away).play,
    ).toBeNull();
    expect(
      planSound(EMPTY_SOUND_STATE, { needs: 1, turn: 1 }, T, { ...on, volume: 0 }, away).play,
    ).toBeNull();
  });

  it("the cool-down: a rise within 10 s of the last chime is silent (dropped), one at 10 s plays", () => {
    const first = planSound(EMPTY_SOUND_STATE, { needs: 1, turn: 0 }, T, on, away);
    const inside = planSound(first.state, { needs: 1, turn: 1 }, T + SOUND_COOLDOWN_MS - 1, on, away);
    expect(inside).toEqual({ play: null, state: first.state });
    expect(planSound(inside.state, { needs: 1, turn: 0 }, T + SOUND_COOLDOWN_MS, on, away).play).toBe(
      "needs",
    );
  });

  it("a your-turn chime never holds back needs you, but needs you holds back your turn", () => {
    const turn = planSound(EMPTY_SOUND_STATE, { needs: 0, turn: 1 }, T, on, away);
    expect(turn.state).toEqual({ lastNeedsAt: Number.NEGATIVE_INFINITY, lastAnyAt: T });
    expect(planSound(turn.state, { needs: 1, turn: 0 }, T + 1, on, away).play).toBe("needs");
    expect(planSound(turn.state, { needs: 0, turn: 1 }, T + 1, on, away).play).toBeNull();
    const needs: SoundState = { lastNeedsAt: T, lastAnyAt: T };
    expect(planSound(needs, { needs: 0, turn: 1 }, T + SOUND_COOLDOWN_MS - 1, on, away).play).toBeNull();
    expect(planSound(needs, { needs: 0, turn: 1 }, T + SOUND_COOLDOWN_MS, on, away).play).toBe("turn");
  });

  it("while the Agents page is in front, needs you still sounds and your turn does not", () => {
    const looking = { looking: true };
    expect(planSound(EMPTY_SOUND_STATE, { needs: 1, turn: 0 }, T, on, looking).play).toBe("needs");
    expect(planSound(EMPTY_SOUND_STATE, { needs: 0, turn: 1 }, T, on, looking)).toEqual({
      play: null,
      state: EMPTY_SOUND_STATE,
    });
  });

  it("the alert kinds: approval, input, failed and stuck are needs you, finished is your turn, cost is neither", () => {
    expect(risesOf(["approval", "input", "failed", "stuck"])).toEqual({ needs: 4, turn: 0 });
    expect(risesOf(["finished", "finished"])).toEqual({ needs: 0, turn: 2 });
    expect(risesOf(["cost"])).toEqual(NO_RISES);
    expect(risesOf([])).toEqual(NO_RISES);
  });
});

describe("the tones (playChime)", () => {
  it("needs you: two rising notes, wired to the output, at the volume's gain", () => {
    const audio = fakeAudio();
    setAudioFactory(audio.factory);
    expect(playChime("needs", 50)).toBe(true);
    expect(audio.chimes).toHaveLength(1);
    const [notes] = audio.chimes;
    expect(notes?.map((n) => n.frequency)).toEqual([659.25, 880]);
    for (const note of notes ?? []) {
      expect(note).toMatchObject({ wave: "sine", started: true, wired: true });
      expect(note.peak).toBeCloseTo(MAX_GAIN * 0.5);
    }
  });

  it("the volume reaches the gain, in proportion, clamped to 0-100", () => {
    expect(peakGain("needs", 100)).toBeCloseTo(MAX_GAIN);
    expect(peakGain("needs", 20)).toBeCloseTo(MAX_GAIN * 0.2);
    expect(peakGain("needs", 150)).toBeCloseTo(MAX_GAIN);
    expect(peakGain("needs", -5)).toBe(0);
    const audio = fakeAudio();
    setAudioFactory(audio.factory);
    playChime("needs", 100);
    playChime("needs", 30);
    expect(audio.chimes.map((c) => c[0]?.peak)).toEqual([
      expect.closeTo(MAX_GAIN, 6) as unknown,
      expect.closeTo(MAX_GAIN * 0.3, 6) as unknown,
    ]);
  });

  it("your turn is softer and lower: one note below the needs-you notes, at half the gain", () => {
    const audio = fakeAudio();
    setAudioFactory(audio.factory);
    playChime("turn", 80);
    const [notes] = audio.chimes;
    expect(notes).toHaveLength(1);
    const note = notes?.[0];
    expect(note?.frequency).toBeLessThan(Math.min(...CHIMES.needs.notes.map((n) => n.frequency)));
    expect(note?.peak).toBeCloseTo(peakGain("needs", 80) / 2);
    expect(note?.wired).toBe(true);
  });

  it("plays nothing (false) at volume 0, without audio, or when the context cannot be made", () => {
    const audio = fakeAudio();
    setAudioFactory(audio.factory);
    expect(playChime("needs", 0)).toBe(false);
    expect(audio.made).toBe(0); // not even a context for a silent chime
    setAudioFactory(() => null);
    expect(playChime("needs", 50)).toBe(false);
    setAudioFactory(() => {
      throw new Error("no audio device");
    });
    expect(playChime("needs", 50)).toBe(false);
    setAudioFactory(undefined); // jsdom has no AudioContext: the page's own factory finds none
    expect(playChime("needs", 50)).toBe(false);
  });

  it("a node that throws is caught: false, nothing else breaks", () => {
    const audio = fakeAudio();
    audio.context.createOscillator = () => {
      throw new Error("refused");
    };
    setAudioFactory(audio.factory);
    expect(playChime("needs", 50)).toBe(false);
  });

  it("one context is reused; a closed one is replaced; a suspended one is woken", async () => {
    const audio = fakeAudio("suspended");
    setAudioFactory(audio.factory);
    playChime("needs", 50);
    await Promise.resolve();
    expect(audio.resumes).toBe(1);
    playChime("needs", 50);
    expect(audio.made).toBe(1);
    expect(audio.resumes).toBe(1); // running now: not woken again
    audio.context.state = "closed";
    playChime("turn", 50);
    expect(audio.made).toBe(2);
  });

  it("review 1: nothing is queued on a suspended context; the chime plays once it runs, if within the deadline", async () => {
    const stuck = fakeAudio("suspended");
    stuck.context.resume = () => Promise.resolve(); // the webview keeps it suspended (no gesture yet)
    setAudioFactory(stuck.factory);
    expect(playChime("needs", 50)).toBe(true);
    await Promise.resolve();
    await Promise.resolve();
    expect(stuck.chimes).toEqual([]); // nothing waits to burst out at the first click

    const slow = fakeAudio("suspended");
    let release: () => void = () => undefined;
    slow.context.resume = () =>
      new Promise<void>((resolve) => {
        release = () => {
          slow.context.state = "running";
          resolve();
        };
      });
    setAudioFactory(slow.factory);
    let t = 0;
    playChime("needs", 50, () => t);
    t = WAKE_DEADLINE_MS + 1;
    release();
    await Promise.resolve();
    await Promise.resolve();
    expect(slow.chimes).toEqual([]); // too late: dropped

    const quick = fakeAudio("suspended");
    setAudioFactory(quick.factory);
    t = 0;
    playChime("turn", 50, () => t);
    t = WAKE_DEADLINE_MS;
    await Promise.resolve();
    await Promise.resolve();
    expect(quick.chimes.map((c) => c.map((n) => n.frequency))).toEqual([[440]]);
  });

  it("a resume that throws at once means no chime (false)", () => {
    const audio = fakeAudio("suspended");
    audio.context.resume = () => {
      throw new Error("closed under us");
    };
    setAudioFactory(audio.factory);
    expect(playChime("needs", 50)).toBe(false);
  });

  it("a refused wake is swallowed", async () => {
    const audio = fakeAudio("suspended");
    audio.context.resume = () => Promise.reject(new Error("no gesture yet"));
    setAudioFactory(audio.factory);
    expect(playChime("needs", 50)).toBe(true); // scheduled; the webview plays it once allowed
    await Promise.resolve();
  });
});

describe("unlocking the audio on the first gesture", () => {
  it("the first pointer or key press makes and wakes the context, once; the remover stops it", async () => {
    const audio = fakeAudio("suspended");
    setAudioFactory(audio.factory);
    const target = new EventTarget() as unknown as Window;
    unlockOnGesture(target);
    expect(audio.made).toBe(0);
    target.dispatchEvent(new Event("keydown"));
    await Promise.resolve();
    expect(audio.made).toBe(1);
    expect(audio.resumes).toBe(1);
    target.dispatchEvent(new Event("pointerdown"));
    expect(audio.made).toBe(1); // listeners removed after the first

    const other = fakeAudio("suspended");
    setAudioFactory(other.factory);
    const quiet = new EventTarget() as unknown as Window;
    unlockOnGesture(quiet)();
    quiet.dispatchEvent(new Event("pointerdown"));
    expect(other.made).toBe(0);
  });

  it("with no audio at all, a gesture does nothing", () => {
    setAudioFactory(() => null);
    const target = new EventTarget() as unknown as Window;
    unlockOnGesture(target);
    expect(() => target.dispatchEvent(new Event("pointerdown"))).not.toThrow();
  });
});
