import { invoke, isTauri } from "@tauri-apps/api/core";
import { fetchPresence } from "@/api/agents";

/** Second review item 6: the demo key (its private half included) is loaded only in a dev build (the demo server,
 * Playwright, Vitest). A release build replaces `import.meta.env.DEV` with false, the branch is dropped and the key's
 * module never reaches the bundle (the report states the grep that checks it). */
function demoKey(): Promise<typeof import("./demoPresenceKey")> {
  return import.meta.env.DEV
    ? import("./demoPresenceKey")
    : Promise.reject(new PresenceError("not_supported"));
}

/*
 * B1: who holds the presence key. In the Tauri app it is this device's Windows Hello, behind three Rust commands
 * (src-tauri/src/presence.rs): the webview only ever sees a public key, a fingerprint verdict and signatures. In a browser
 * (the demo server, Playwright) a demo signer with a fixed, public key stands in (`demoPresenceKey.ts`), clearly labelled
 * in Settings; the real collector refuses its fingerprint, and the app's Rust side refuses a collector that trusts it.
 */

export const PRESENCE_ERRORS = ["not_supported", "not_enrolled", "mismatch", "cancelled", "failed"] as const;
export type PresenceErrorCode = (typeof PRESENCE_ERRORS)[number];

export class PresenceError extends Error {
  constructor(readonly code: PresenceErrorCode) {
    super(code);
    this.name = "PresenceError";
  }
}

/** The purposes a signature can be for (Rust has the same fixed list; `mc-approve-v1` is reserved and refused). */
export type PresencePurpose =
  "mc-launch-v1" | "mc-enrol-v1" | "mc-remove-v1" | "mc-settings-v1" | PromotionPurpose;

/**
 * 5.2 D3: a loop version's go-live, revert and shadow start, an A/B run (D5: issued at ab/prepare) and a promotion card's
 * decision each sign under their own purpose, so a signature for one is never valid for another.
 */
export const PROMOTION_PURPOSES = [
  "mc-golive-v1",
  "mc-revert-v1",
  "mc-shadow-v1",
  "mc-ab-v1",
  "mc-card-v1",
] as const;
export type PromotionPurpose = (typeof PROMOTION_PURPOSES)[number];

export interface HelloStatus {
  supported: boolean;
  /** This device's Hello holds the app's key. */
  enrolled_here: boolean;
  /** The key the collector trusts (null: none). */
  collector_fingerprint: string | null;
  /** The collector's key IS this device's Hello key. False: launches stay off. */
  matches: boolean;
}

export interface HelloKey {
  public_key_spki_der_b64: string;
  tpm_backed: boolean | null;
}

export interface PresenceSigner {
  /** True for the browser stand-in (Settings says so). */
  readonly demo: boolean;
  status(): Promise<HelloStatus>;
  /** Creates the key (shows Hello) or reads the existing one. */
  enroll(): Promise<HelloKey>;
  /** Signs `purpose \0 message` (shows Hello every time), after checking the collector's key is this device's. */
  sign(purpose: PresencePurpose, message: Uint8Array): Promise<string>;
}

export function asPresenceError(error: unknown): PresenceError {
  if (error instanceof PresenceError) return error;
  const code = typeof error === "string" ? error : null;
  return new PresenceError(PRESENCE_ERRORS.find((known) => known === code) ?? "failed");
}

export function toBase64(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text);
}

export function fromBase64(text: string): Uint8Array<ArrayBuffer> {
  const raw = atob(text);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
}

const PRINTABLE = /^[\x21-\x7e]{1,256}$/;

/** `core.agents.presence.message`: printable-ASCII fields joined by NUL (so two requests never encode alike). */
export function presenceMessage(...fields: string[]): Uint8Array {
  if (fields.length === 0 || !fields.every((field) => PRINTABLE.test(field)))
    throw new PresenceError("failed");
  return new TextEncoder().encode(fields.join("\0"));
}

/** Lowercase hex SHA-256 of a key's SPKI DER (base64): its fingerprint, as the collector computes it. */
export async function keyFingerprint(spkiB64: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", fromBase64(spkiB64));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** The Rust commands. An error is one of the five fixed words (no OS text). */
export const tauriPresenceSigner: PresenceSigner = {
  demo: false,
  async status() {
    try {
      return await invoke<HelloStatus>("presence_status");
    } catch (error: unknown) {
      throw asPresenceError(error);
    }
  },
  async enroll() {
    try {
      return await invoke<HelloKey>("presence_enroll");
    } catch (error: unknown) {
      throw asPresenceError(error);
    }
  },
  async sign(purpose, message) {
    try {
      const answer = await invoke<{ signature_b64: string }>("presence_sign", {
        purpose,
        messageB64: toBase64(message),
      });
      return answer.signature_b64;
    } catch (error: unknown) {
      throw asPresenceError(error);
    }
  },
};

/** The browser stand-in: this "device" always holds the demo key; the same mismatch rule as Rust's before signing. */
export function createDemoPresenceSigner(
  collectorFingerprint: () => Promise<string | null> = async () => (await fetchPresence()).fingerprint,
): PresenceSigner {
  let key: Promise<CryptoKey> | null = null;
  const privateKey = () =>
    (key ??= demoKey().then((demo) =>
      crypto.subtle.importKey(
        "jwk",
        demo.DEMO_PRESENCE_JWK,
        { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
        false,
        ["sign"],
      ),
    ));
  const collector = async () => {
    try {
      return await collectorFingerprint();
    } catch {
      throw new PresenceError("failed");
    }
  };
  return {
    demo: true,
    async status() {
      const fingerprint = await collector();
      return {
        supported: true,
        enrolled_here: true,
        collector_fingerprint: fingerprint,
        matches: fingerprint === (await demoKey()).DEMO_PRESENCE_FINGERPRINT,
      };
    },
    async enroll() {
      return { public_key_spki_der_b64: (await demoKey()).DEMO_PRESENCE_SPKI_B64, tpm_backed: null };
    },
    async sign(purpose, message) {
      // like Rust: an enrolment (of this key only, which the collector checks with its last accepted key) is signed
      // whatever the collector's key file holds; a launch or a removal needs the collector to trust this key
      if (purpose !== "mc-enrol-v1" && (await collector()) !== (await demoKey()).DEMO_PRESENCE_FINGERPRINT)
        throw new PresenceError("mismatch");
      const data = new Uint8Array(purpose.length + 1 + message.length);
      data.set(new TextEncoder().encode(purpose), 0);
      data.set(message, purpose.length + 1);
      const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", await privateKey(), data);
      return toBase64(new Uint8Array(signature));
    },
  };
}

let signer: PresenceSigner | null = null;

/** A release build outside Tauri (no Hello, and no demo key in the bundle): Hello is simply not available. */
export const unavailablePresenceSigner: PresenceSigner = {
  demo: false,
  status: () =>
    Promise.resolve({ supported: false, enrolled_here: false, collector_fingerprint: null, matches: false }),
  enroll: () => Promise.reject(new PresenceError("not_supported")),
  sign: () => Promise.reject(new PresenceError("not_supported")),
};

/** The signer for this build: Hello inside Tauri, the demo one in a dev browser build, none in a release browser build. */
export function getPresenceSigner(): PresenceSigner {
  signer ??= isTauri()
    ? tauriPresenceSigner
    : import.meta.env.DEV
      ? createDemoPresenceSigner()
      : unavailablePresenceSigner;
  return signer;
}

/** Tests: replace the signer (null: back to the build's own). */
export function setPresenceSigner(value: PresenceSigner | null): void {
  signer = value;
}
