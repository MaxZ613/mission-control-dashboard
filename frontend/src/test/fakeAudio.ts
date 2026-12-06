import type { AudioContextLike, GainLike, OscillatorLike, ParamLike } from "@/alerts/sound";

/*
 * 5.2 SA: a fake audio context for the chime's one seam (setAudioFactory): it records what would have played and never
 * makes a sound. One chime reads `currentTime` once (src/alerts/sound.ts playChime), so each read opens a new chime and
 * the notes made after it belong to it.
 */

export interface PlayedNote {
  frequency: number;
  wave: OscillatorType;
  /** the gain the note's envelope rises to */
  peak: number;
  started: boolean;
  /** connected oscillator -> gain -> the context's output */
  wired: boolean;
}

export interface FakeAudio {
  context: AudioContextLike & { state: string };
  /** every chime so far, each its notes */
  chimes: PlayedNote[][];
  /** how many contexts the factory made */
  made: number;
  resumes: number;
  factory: () => AudioContextLike;
}

type FakeGain = GainLike & { out?: unknown; peak: number };

function param(onLinear?: (value: number) => void, onSet?: (value: number) => void): ParamLike {
  return {
    setValueAtTime: (value: number) => {
      onSet?.(value);
    },
    linearRampToValueAtTime: (value: number) => {
      onLinear?.(value);
    },
    exponentialRampToValueAtTime: () => undefined,
  };
}

export function fakeAudio(initialState = "running"): FakeAudio {
  const destination = { output: true };
  const fake: FakeAudio = {
    chimes: [],
    made: 0,
    resumes: 0,
    factory: () => {
      fake.made += 1;
      return fake.context;
    },
    context: {
      state: initialState,
      destination,
      get currentTime() {
        fake.chimes.push([]);
        return 12.5;
      },
      resume() {
        fake.resumes += 1;
        fake.context.state = "running";
        return Promise.resolve();
      },
      createOscillator(): OscillatorLike {
        const note: PlayedNote = { frequency: 0, wave: "square", peak: 0, started: false, wired: false };
        fake.chimes.at(-1)?.push(note);
        let gain: FakeGain | undefined;
        const osc: OscillatorLike = {
          get type() {
            return note.wave;
          },
          set type(value: OscillatorType) {
            note.wave = value;
          },
          frequency: param(undefined, (value) => {
            note.frequency = value;
          }),
          connect: (target: GainLike) => {
            gain = target as FakeGain;
            return target;
          },
          start: () => {
            note.started = true;
            note.peak = gain?.peak ?? 0;
            note.wired = gain?.out === destination;
          },
          stop: () => undefined,
        };
        return osc;
      },
      createGain(): GainLike {
        const node: FakeGain = {
          peak: 0,
          gain: param((value) => {
            node.peak = Math.max(node.peak, value);
          }),
          connect: (target: unknown) => {
            node.out = target;
            return target;
          },
        };
        return node;
      },
    },
  };
  return fake;
}
