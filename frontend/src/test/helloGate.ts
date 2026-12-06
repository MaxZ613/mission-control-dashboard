import type { HelloGateAction, PreparedHello } from "@/api/agents";
import { HELLO_GATE_SUMMARIES } from "@/security/helloGate";
import { PresenceError, type PresencePurpose, type PresenceSigner } from "@/security/presenceSigner";

/* 5.2 AS test helpers: a prepared Hello approval as the backend serves it, and a stand-in signer that records what it
 * was asked to sign (shape only: the collector's real check is tested in tests/test_hello_gates_as.py). */

export const GATE_ID = "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30";
export const GATE_NONCE = "b".repeat(32);
export const GATE_SIGNATURE = "c2lnbmVk";

export function preparedFor(action: HelloGateAction, overrides: Partial<PreparedHello> = {}): PreparedHello {
  return {
    ok: true,
    action,
    id: GATE_ID,
    nonce: GATE_NONCE,
    summary: HELLO_GATE_SUMMARIES[action],
    expires_in_s: 120,
    presence: true,
    ...overrides,
  };
}

export interface SignCall {
  purpose: PresencePurpose;
  text: string;
}

/** A signer that answers `outcome` ("ok": GATE_SIGNATURE; a PresenceError code: that refusal) and records each ask. */
export function helloSigner(outcome: "ok" | PresenceError["code"] = "ok"): {
  signer: PresenceSigner;
  calls: SignCall[];
} {
  const calls: SignCall[] = [];
  const signer: PresenceSigner = {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign: (purpose, message) => {
      calls.push({ purpose, text: new TextDecoder().decode(message) });
      return outcome === "ok" ? Promise.resolve(GATE_SIGNATURE) : Promise.reject(new PresenceError(outcome));
    },
  };
  return { signer, calls };
}

/** What the gate signs for a prepared approval: `id \0 nonce \0 sha256(summary)` (hex), as text. */
export async function expectedText(prepared: PreparedHello): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(prepared.summary));
  const hex = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
  return `${prepared.id}\0${prepared.nonce}\0${hex}`;
}

export const PROOF = { id: GATE_ID, nonce: GATE_NONCE, signature: GATE_SIGNATURE };
