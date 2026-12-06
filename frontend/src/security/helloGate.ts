import { launchMessage } from "@/agents/launchMessage";
import { sha256Hex } from "@/api/agentsSigner";
import { prepareHelloGate, type HelloGateAction, type HelloProof, type PreparedHello } from "@/api/agents";
import { ApiError } from "@/api/client";
import { settingsPath } from "@/shell/settingsLink";
import {
  asPresenceError,
  getPresenceSigner,
  PresenceError,
  type PresencePurpose,
  type PresenceSigner,
} from "./presenceSigner";

/*
 * 5.2 AS: the wipe, turning start-at-logon off, and pairing or unpairing the desk ask for Windows Hello, as launches do.
 * The collector prepares one approval (a challenge bound to a fresh id, and the fixed sentence below for the action);
 * this checks the sentence is exactly the one for the move the user asked for, signs
 * `id \0 nonce \0 sha256(sentence)` (mc-settings-v1, the shape the installed app's Rust signer already takes), and hands
 * the answer back for the move's own request. The collector checks it once, before anything changes.
 */

/** B8a's purpose (core/agents/hello_gate.py PURPOSE): no new purpose, so no Rust change (the app is still rebuilt as
 * usual: this frontend is bundled into it). */
export const HELLO_GATE_PURPOSE: PresencePurpose = "mc-settings-v1";

/** What Hello approves, word for word (core/agents/hello_gate.py SUMMARIES; a test checks both say the same). */
export const HELLO_GATE_SUMMARIES: Record<HelloGateAction, string> = {
  wipe: "Wipe all agents data on this computer. The salt is kept.",
  wipe_salt:
    "Wipe all agents data on this computer and reset the salt (the project names go too). Loop history and the unseen-look counts are kept.",
  autostart_off: "Stop starting the collector at logon, and stop the running collector.",
  desk_pair: "Pair the desk: a new desk key, which ends any older one.",
  desk_unpair: "Unpair the desk: its key is removed and its commands are refused.",
};

let gateDigests: Promise<Set<string>> | null = null;

/** Review (AS #1): is this digest one of the gate sentences' own? B8a's settings dialog signs, under the same purpose, a
 * digest the collector serves; it refuses one of these, so a forged settings prepare can't get a wipe, autostart-off or
 * pairing approval out of a "settings change" Hello prompt. */
export async function isHelloGateDigest(hex: string): Promise<boolean> {
  gateDigests ??= Promise.all(Object.values(HELLO_GATE_SUMMARIES).map((s) => sha256Hex(s))).then(
    (all) => new Set(all),
  );
  return (await gateDigests).has(hex.toLowerCase());
}

/** The collector asked to approve a sentence that is not this move's: nothing is signed. */
export class HelloSummaryError extends Error {
  constructor() {
    super("summary");
    this.name = "HelloSummaryError";
  }
}

export interface HelloGateDeps {
  prepare?: (action: HelloGateAction) => Promise<PreparedHello>;
  signer?: PresenceSigner;
}

/** Prepare, check the sentence, ask Windows Hello. Throws an ApiError (prepare), a HelloSummaryError or a PresenceError
 * (Hello said no, or is not here); nothing has changed in any of those cases. */
export async function approveWithHello(
  action: HelloGateAction,
  deps: HelloGateDeps = {},
): Promise<HelloProof> {
  const prepared = await (deps.prepare ?? prepareHelloGate)(action);
  if (prepared.action !== action || prepared.summary !== HELLO_GATE_SUMMARIES[action])
    throw new HelloSummaryError();
  const signer = deps.signer ?? getPresenceSigner();
  const signature = await signer.sign(
    HELLO_GATE_PURPOSE,
    await launchMessage(prepared.id, prepared.nonce, prepared.summary),
  );
  return { id: prepared.id, nonce: prepared.nonce, signature };
}

export const HELLO_GATE_NOTE = "Windows Hello asks you to confirm this.";
const LAUNCH_SETTINGS = settingsPath("launch");

/** A Hello step's failure in words, or null when it is not one (the caller's own words then). `refused` says what a Hello
 * "no" left as it was ("Windows Hello did not approve the wipe. Nothing was wiped."). */
export function helloGateProblem(error: unknown, refused: string): string | null {
  if (error instanceof HelloSummaryError)
    return "The collector asked Windows Hello to approve something else, so nothing was asked. Nothing was changed.";
  if (error instanceof PresenceError) {
    const code = asPresenceError(error).code;
    if (code === "mismatch")
      return `This device's Hello key is not the one the collector trusts (${LAUNCH_SETTINGS}). Nothing was changed.`;
    if (code === "not_supported" || code === "not_enrolled")
      return `Windows Hello is not available here (${LAUNCH_SETTINGS}). Nothing was changed.`;
    return refused;
  }
  if (error instanceof ApiError) {
    switch (error.error) {
      case "presence unavailable":
        return `Windows Hello is not on for the dashboard yet: enrol the Hello key in ${LAUNCH_SETTINGS}. Nothing was changed.`;
      case "hello required":
      case "proof refused":
        return "Windows Hello's answer was not accepted. Nothing was changed.";
      case "unknown change":
      case "expired":
        return "That approval expired or was already used. Nothing was changed: try again.";
      case "too many pending":
        return "Too many approvals are waiting. Nothing was changed: try again in a minute.";
      default:
        return null;
    }
  }
  return null;
}
