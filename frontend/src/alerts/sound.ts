import { useCallback, useEffect, useRef } from "react";
import type { AlertKind } from "@/api/agents";
import { useSettings } from "@/settings";
import type { SoundSettings } from "@/settings/schema";

/*
 * 5.2 SA: a short chime when something new needs the user (and, softer and off by default, when a turn is theirs).
 *
 * Played by the app itself with Web Audio and generated tones: no audio files, no dependency, and no Windows
 * notification, so it is heard with notifications off or muted. What rose comes from the toasts' own rise detection (the
 * scheduler's handled ids, the launch requests' ids): this file only decides whether a rise is worth a sound
 * (`planSound`, pure) and plays it (`playChime`). The one seam is the audio context: the tests replace its factory
 * (`setAudioFactory`), the e2e replaces `window.AudioContext`, and no test ever makes a real sound.
 *
 * The rules (the brief's, with the choices recorded in docs/briefs/s5-2-sound-alert-report.md):
 *   - one sound per rise, however many items rose together; nothing for what was open when the app started, and nothing
 *     twice for one item (both from the rise detection);
 *   - a cool-down of SOUND_COOLDOWN_MS: a rise within it of the last sound is silent (dropped, not delayed); a "needs
 *     you" rise is never held back by a "your turn" chime, and when both rise together only "needs you" sounds;
 *   - "your turn" is silent while the window is in front with the Agents page open (the user is looking at it); "needs
 *     you" still sounds then;
 *   - each level has its own switch, and a volume of 0 is silence. The toast switches do not apply: the chime is meant
 *     for when the toasts are off.
 */

export type SoundLevel = "needs" | "turn";

export const SOUND_COOLDOWN_MS = 10_000;

/** The alert kinds that are "needs you" (the badge's set: approval, input, failure, may be stuck) and "your turn". The
 * cost alert is neither: it is not in the needs-you count either. */
export const LEVEL_OF: Partial<Record<AlertKind, SoundLevel>> = {
  approval: "needs",
  input: "needs",
  failed: "needs",
  stuck: "needs",
  finished: "turn",
};

/** What rose in one step, per level. */
export interface Rises {
  needs: number;
  turn: number;
}

export const NO_RISES: Rises = { needs: 0, turn: 0 };

export function risesOf(kinds: readonly AlertKind[]): Rises {
  let needs = 0;
  let turn = 0;
  for (const kind of kinds) {
    const level = LEVEL_OF[kind];
    if (level === "needs") needs += 1;
    else if (level === "turn") turn += 1;
  }
  return { needs, turn };
}

/** When the last chime of each kind played (-Infinity: never). */
export interface SoundState {
  lastNeedsAt: number;
  lastAnyAt: number;
}

export const EMPTY_SOUND_STATE: SoundState = {
  lastNeedsAt: Number.NEGATIVE_INFINITY,
  lastAnyAt: Number.NEGATIVE_INFINITY,
};

/** Which chime (if any) the rises of one step get, and the next state. */
export function planSound(
  state: SoundState,
  rises: Rises,
  now: number,
  prefs: SoundSettings,
  { looking }: { looking: boolean },
): { play: SoundLevel | null; state: SoundState } {
  if (prefs.volume <= 0) return { play: null, state };
  if (rises.needs > 0 && prefs.needs && now - state.lastNeedsAt >= SOUND_COOLDOWN_MS)
    return { play: "needs", state: { lastNeedsAt: now, lastAnyAt: now } };
  if (rises.turn > 0 && prefs.turn && !looking && now - state.lastAnyAt >= SOUND_COOLDOWN_MS)
    return { play: "turn", state: { ...state, lastAnyAt: now } };
  return { play: null, state };
}

/* --- the tones ---------------------------------------------------------------------------------------------------- */

/** One note: its pitch (Hz), when it starts after the chime does, and how long it lasts (seconds). */
export interface Note {
  frequency: number;
  at: number;
  duration: number;
}

/** "Needs you": two quick rising notes (E5, A5). "Your turn": one lower, longer note (A4), at half the loudness. */
export const CHIMES: Record<SoundLevel, { notes: readonly Note[]; wave: OscillatorType; loudness: number }> =
  {
    needs: {
      notes: [
        { frequency: 659.25, at: 0, duration: 0.16 },
        { frequency: 880, at: 0.17, duration: 0.24 },
      ],
      wave: "sine",
      loudness: 1,
    },
    turn: { notes: [{ frequency: 440, at: 0, duration: 0.32 }], wave: "sine", loudness: 0.5 },
  };

/** The peak gain at volume 100 (a full-scale sine is harsh; this is a clear but polite chime). */
export const MAX_GAIN = 0.3;

/** The gain a note peaks at, for a level and a 0-100 volume. */
export const peakGain = (level: SoundLevel, volume: number): number =>
  (MAX_GAIN * CHIMES[level].loudness * Math.min(100, Math.max(0, volume))) / 100;

const SILENT = 0.0001; // an exponential ramp cannot reach 0
const ATTACK = 0.012;
const LEAD = 0.02; // the chime starts just after "now", so the first note is never cut

/** What this file needs of Web Audio (a real AudioContext is one; the tests' fake is another). */
export interface ParamLike {
  setValueAtTime(value: number, time: number): unknown;
  linearRampToValueAtTime(value: number, time: number): unknown;
  exponentialRampToValueAtTime(value: number, time: number): unknown;
}
export interface OscillatorLike {
  type: OscillatorType;
  frequency: ParamLike;
  connect(destination: GainLike): unknown;
  start(when?: number): void;
  stop(when?: number): void;
}
export interface GainLike {
  gain: ParamLike;
  connect(destination: unknown): unknown;
}
export interface AudioContextLike {
  readonly currentTime: number;
  readonly state: string;
  readonly destination: unknown;
  resume(): Promise<void>;
  createOscillator(): OscillatorLike;
  createGain(): GainLike;
}

export type AudioFactory = () => AudioContextLike | null;

/** The real factory: the page's AudioContext, or null where there is none (jsdom, an old webview). */
const browserFactory: AudioFactory = () => {
  if (typeof globalThis.AudioContext !== "function") return null;
  // A real context is an AudioContextLike in every way this file uses it; only `connect`'s DOM overloads (AudioNode or
  // AudioParam) do not line up with the narrow GainLike, and the node passed to it is always a real context's gain node.
  return new globalThis.AudioContext() as unknown as AudioContextLike;
};

let factory: AudioFactory = browserFactory;
let context: AudioContextLike | null = null;

/** Tests: replace the audio context's factory (undefined: back to the page's own). Drops the context made so far. */
export function setAudioFactory(next: AudioFactory | undefined): void {
  factory = next ?? browserFactory;
  context = null;
}

/** One context for the page, made on first use (and again after it was closed). Null when none can be made. */
function audio(): AudioContextLike | null {
  if (context !== null && context.state !== "closed") return context;
  try {
    context = factory();
  } catch {
    context = null; // the webview refused (too many contexts, no audio device): no sound, nothing else changes
  }
  return context;
}

/** A context made before the user touched the page may start suspended (the webview's autoplay rule): ask it to run. */
function wake(ctx: AudioContextLike): void {
  if (ctx.state === "suspended") void ctx.resume().catch(() => undefined);
}

/** A chime waits at most this long for a suspended context to run; later it is dropped (review finding 1). */
export const WAKE_DEADLINE_MS = 1000;

/**
 * Plays the chime for `level` at `volume` (0-100). Returns false when nothing could play (no audio, volume 0): the
 * Settings test button says so. Never throws.
 *
 * Notes are scheduled only on a running context: a suspended context's clock stands still, so notes queued on it would
 * all play at once, late and summed, the moment it first runs (review finding 1). A suspended context is asked to run,
 * and the chime plays if it does within WAKE_DEADLINE_MS; otherwise it is dropped.
 */
export function playChime(level: SoundLevel, volume: number, clock: () => number = Date.now): boolean {
  const peak = peakGain(level, volume);
  if (peak <= 0) return false;
  const ctx = audio();
  if (ctx === null) return false;
  if (ctx.state === "running") return schedule(ctx, level, peak);
  const asked = clock();
  try {
    ctx
      .resume()
      .then(() => {
        if (ctx.state === "running" && clock() - asked <= WAKE_DEADLINE_MS) schedule(ctx, level, peak);
      })
      .catch(() => undefined);
  } catch {
    return false;
  }
  return true;
}

function schedule(ctx: AudioContextLike, level: SoundLevel, peak: number): boolean {
  try {
    const chime = CHIMES[level];
    const start = ctx.currentTime + LEAD;
    for (const note of chime.notes) {
      const t = start + note.at;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = chime.wave;
      osc.frequency.setValueAtTime(note.frequency, t);
      gain.gain.setValueAtTime(SILENT, t);
      gain.gain.linearRampToValueAtTime(peak, t + ATTACK);
      gain.gain.exponentialRampToValueAtTime(SILENT, t + note.duration);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t);
      osc.stop(t + note.duration + 0.02);
    }
    return true;
  } catch {
    return false;
  }
}

/**
 * The chime for the alert hook: a function that takes one step's rises and plays what `planSound` allows, with the
 * settings in force at that moment. `looking`: the window is in front with the Agents page open. Also unlocks the audio
 * on the first gesture (below).
 */
export function useChime({ looking, now }: { looking: boolean; now: () => number }): (rises: Rises) => void {
  const state = useRef<SoundState>(EMPTY_SOUND_STATE);
  const lookingRef = useRef(looking);
  const nowRef = useRef(now);
  useEffect(() => {
    lookingRef.current = looking;
    nowRef.current = now;
  });
  useEffect(() => unlockOnGesture(), []);
  return useCallback((rises: Rises) => {
    const prefs = useSettings.getState().notifications.sound;
    const step = planSound(state.current, rises, nowRef.current(), prefs, { looking: lookingRef.current });
    state.current = step.state;
    if (step.play !== null) playChime(step.play, prefs.volume);
  }, []);
}

/**
 * The webview lets a context run only after the user has touched the page. The first click or key press anywhere makes
 * (or wakes) the context, so a chime later, with the window in the background, is heard. Returns the remover.
 */
export function unlockOnGesture(
  target: Pick<Window, "addEventListener" | "removeEventListener"> = window,
): () => void {
  const unlock = () => {
    remove();
    const ctx = audio();
    if (ctx !== null) wake(ctx);
  };
  const remove = () => {
    target.removeEventListener("pointerdown", unlock, true);
    target.removeEventListener("keydown", unlock, true);
  };
  target.addEventListener("pointerdown", unlock, true);
  target.addEventListener("keydown", unlock, true);
  return remove;
}
