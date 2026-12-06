import { sha256Hex } from "@/api/agentsSigner";
import { presenceMessage, type PresencePurpose } from "@/security/presenceSigner";

/**
 * B7: what a launch's Windows Hello signature covers, `launch_id \0 nonce \0 hex(sha256(summary))` under the purpose
 * mc-launch-v1 (B1's signer prefixes `purpose \0` itself; B1's Rust signs nothing else for this purpose). Every field is
 * lowercase: the launch id is a uuid, the nonce 32 hex. The collector rebuilds the same bytes from what prepare stored.
 */
export const LAUNCH_PURPOSE: PresencePurpose = "mc-launch-v1";

export async function launchMessage(launchId: string, nonce: string, summary: string): Promise<Uint8Array> {
  return presenceMessage(launchId, nonce, await sha256Hex(summary));
}

/**
 * B8a H2: what a settings change's Hello signature covers, `change_id \0 nonce \0 doc_sha256` under mc-settings-v1: the
 * digest of the approval doc the collector will store (shown as the summary's last line), as the collector served it.
 */
export const SETTINGS_PURPOSE: PresencePurpose = "mc-settings-v1";

export function settingsMessage(changeId: string, nonce: string, docSha256: string): Uint8Array {
  return presenceMessage(changeId, nonce, docSha256);
}
