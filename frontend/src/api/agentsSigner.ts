import { invoke, isTauri } from "@tauri-apps/api/core";

/**
 * Who signs agents API requests (stage 3 A3; docs/v3-collector-channel.md §3.4, §3.5). In the Tauri app the Rust side
 * holds the app secret and signs: the webview only ever sees signatures and verdicts, never the key. In a browser (the
 * demo server, Playwright) there is no Rust side, so a demo signer with a well-known key stands in; only the demo server
 * accepts it (the real `server.py` refuses this key: `core/agents/api.py` `load_app_key`, and a test).
 */
export interface AgentsSigner {
  /** The `X-MC-Auth` value for one request: the method, the raw path with its query, the hex SHA-256 of the body. */
  sign(method: "GET" | "POST", path: string, bodySha256Hex: string): Promise<string>;
  /** True only when `proof` is the server's `X-MC-Auth-Response` for the request with `nonce`, this status and body. */
  verify(nonce: string, status: number, bodySha256Hex: string, proof: string): Promise<boolean>;
}

/** The demo signer's key (public on purpose; the same bytes as `core.agents.api.DEMO_KEY`). Never a real secret. */
export const DEMO_KEY_HEX = "2ee9135b562ba25607ed6c1a" + "ac4af2a38cbf49c42648" + "d2e1ac705d69995d4fae";

const encoder = new TextEncoder();

export function toHex(bytes: ArrayBuffer): string {
  return Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
}

function fromHex(hex: string): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
}

export async function sha256Hex(data: string): Promise<string> {
  return toHex(await crypto.subtle.digest("SHA-256", encoder.encode(data)));
}

const HEX = /^[0-9a-f]+$/;

/** The nonce inside an `X-MC-Auth` value (`v1.<ts>.<nonce>.<mac>`), or null when the value has another shape. */
export function nonceOf(header: string): string | null {
  const parts = header.split(".");
  const nonce = parts[2];
  return parts.length === 4 && nonce?.length === 32 && HEX.test(nonce) ? nonce : null;
}

/** HMAC-SHA256 with a key in WebCrypto (non-extractable). `now` and `nonce` are injectable for the vector tests. */
export function createHmacSigner(
  keyHex: string,
  options: { now?: () => number; nonce?: () => string } = {},
): AgentsSigner {
  const now = options.now ?? Date.now;
  const nonce = options.nonce ?? (() => toHex(crypto.getRandomValues(new Uint8Array(16)).buffer));
  const keyPromise = crypto.subtle.importKey(
    "raw",
    fromHex(keyHex),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign", "verify"],
  );
  const mac = async (parts: readonly string[]) =>
    toHex(await crypto.subtle.sign("HMAC", await keyPromise, encoder.encode(parts.join("\0"))));
  return {
    async sign(method, path, bodySha256Hex) {
      const ts = String(now()).padStart(13, "0");
      const n = nonce();
      const digest = await mac(["mc-api-req-v1", ts, n, method, path, bodySha256Hex]);
      return `v1.${ts}.${n}.${digest}`;
    },
    async verify(n, status, bodySha256Hex, proof) {
      if (!/^[0-9a-f]{64}$/.test(proof)) return false;
      const expected = await mac(["mc-api-resp-v1", n, String(status), bodySha256Hex]);
      // constant time is not needed here (the demo key is public); the Rust signer uses hmac's verify_slice
      return expected === proof;
    },
  };
}

/** The Rust commands (`src-tauri/src/signing.rs`). The key never leaves Rust. */
export const tauriSigner: AgentsSigner = {
  sign: (method, path, bodySha256Hex) => invoke<string>("sign_request", { method, path, bodySha256Hex }),
  verify: (nonce, status, bodySha256Hex, proof) =>
    invoke<boolean>("verify_response", { nonce, status, bodySha256Hex, proof }),
};

let signer: AgentsSigner | null = null;

/** The signer for this build: the Rust one inside Tauri, the demo one in a browser. */
export function getAgentsSigner(): AgentsSigner {
  signer ??= isTauri() ? tauriSigner : createHmacSigner(DEMO_KEY_HEX);
  return signer;
}

/** Test hook. */
export function setAgentsSigner(value: AgentsSigner | null): void {
  signer = value;
}
