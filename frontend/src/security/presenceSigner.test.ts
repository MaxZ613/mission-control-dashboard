import { invoke } from "@tauri-apps/api/core";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DEMO_PRESENCE_FINGERPRINT, DEMO_PRESENCE_SPKI_B64 } from "./demoPresenceKey";
import {
  asPresenceError,
  createDemoPresenceSigner,
  fromBase64,
  getPresenceSigner,
  keyFingerprint,
  PresenceError,
  presenceMessage,
  setPresenceSigner,
  tauriPresenceSigner,
  toBase64,
  unavailablePresenceSigner,
} from "./presenceSigner";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => false }));
const invoked = vi.mocked(invoke);

afterEach(() => {
  invoked.mockReset();
  setPresenceSigner(null);
  vi.unstubAllEnvs();
});

async function verifies(signatureB64: string, data: Uint8Array): Promise<boolean> {
  const key = await crypto.subtle.importKey(
    "spki",
    fromBase64(DEMO_PRESENCE_SPKI_B64),
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["verify"],
  );
  return crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, fromBase64(signatureB64), new Uint8Array(data));
}

const bytes = (text: string) => new TextEncoder().encode(text);

describe("the presence signer", () => {
  it("the demo key's fingerprint is the one the collector and Rust refuse", async () => {
    expect(await keyFingerprint(DEMO_PRESENCE_SPKI_B64)).toBe(DEMO_PRESENCE_FINGERPRINT);
  });

  it("messages are printable-ASCII fields joined by NUL, and nothing else", () => {
    expect(presenceMessage("abc", "def")).toEqual(bytes("abc\0def"));
    for (const bad of [[], [""], ["a\0b"], ["a b"], ["café"], ["x".repeat(257)]])
      expect(() => presenceMessage(...bad)).toThrow(PresenceError);
  });

  it("base64 round-trips bytes", () => {
    const all = new Uint8Array(256).map((_, i) => i);
    expect(fromBase64(toBase64(all))).toEqual(all);
    expect(toBase64(bytes("fo"))).toBe("Zm8=");
  });

  it("errors are one of the five words; anything else is failed", () => {
    for (const code of ["not_supported", "not_enrolled", "mismatch", "cancelled", "failed"] as const)
      expect(asPresenceError(code).code).toBe(code);
    for (const other of ["The operation was cancelled by the user (0x800704C7)", 5, null, new Error("x")])
      expect(asPresenceError(other).code).toBe("failed");
    const known = new PresenceError("mismatch");
    expect(asPresenceError(known)).toBe(known);
  });

  it("the demo signer signs purpose NUL message with the demo key, after checking the collector trusts it", async () => {
    const signer = createDemoPresenceSigner(() => Promise.resolve(DEMO_PRESENCE_FINGERPRINT));
    expect(signer.demo).toBe(true);
    expect(await signer.status()).toEqual({
      supported: true,
      enrolled_here: true,
      collector_fingerprint: DEMO_PRESENCE_FINGERPRINT,
      matches: true,
    });
    expect(await signer.enroll()).toEqual({
      public_key_spki_der_b64: DEMO_PRESENCE_SPKI_B64,
      tpm_backed: null,
    });
    const message = presenceMessage("0".repeat(32), DEMO_PRESENCE_FINGERPRINT);
    const signature = await signer.sign("mc-remove-v1", message);
    expect(fromBase64(signature)).toHaveLength(256);
    expect(
      await verifies(signature, bytes(`mc-remove-v1\0${"0".repeat(32)}\0${DEMO_PRESENCE_FINGERPRINT}`)),
    ).toBe(true);
    expect(
      await verifies(signature, bytes(`mc-enrol-v1\0${"0".repeat(32)}\0${DEMO_PRESENCE_FINGERPRINT}`)),
    ).toBe(false);
  });

  it("the demo signer refuses a collector that trusts another key (or none), like Rust", async () => {
    for (const other of ["a".repeat(64), null]) {
      const signer = createDemoPresenceSigner(() => Promise.resolve(other));
      expect((await signer.status()).matches).toBe(false);
      await expect(signer.sign("mc-launch-v1", bytes("m"))).rejects.toMatchObject({ code: "mismatch" });
      await expect(signer.sign("mc-remove-v1", bytes("m"))).rejects.toMatchObject({ code: "mismatch" });
      // like Rust (second review item 1): an enrolment of this key is signed whatever the collector holds
      const message = presenceMessage("0".repeat(32), DEMO_PRESENCE_FINGERPRINT);
      const signature = await signer.sign("mc-enrol-v1", message);
      expect(
        await verifies(signature, bytes(`mc-enrol-v1\0${"0".repeat(32)}\0${DEMO_PRESENCE_FINGERPRINT}`)),
      ).toBe(true);
    }
    const down = createDemoPresenceSigner(() => Promise.reject(new Error("down")));
    await expect(down.status()).rejects.toMatchObject({ code: "failed" });
  });

  it("the Tauri signer calls the three commands and maps their errors", async () => {
    invoked.mockResolvedValueOnce({
      supported: true,
      enrolled_here: false,
      collector_fingerprint: null,
      matches: false,
    });
    expect((await tauriPresenceSigner.status()).supported).toBe(true);
    expect(invoked).toHaveBeenLastCalledWith("presence_status");
    invoked.mockResolvedValueOnce({ public_key_spki_der_b64: "AAAA", tpm_backed: true });
    expect(await tauriPresenceSigner.enroll()).toEqual({ public_key_spki_der_b64: "AAAA", tpm_backed: true });
    expect(invoked).toHaveBeenLastCalledWith("presence_enroll");
    invoked.mockResolvedValueOnce({ signature_b64: "c2ln" });
    expect(await tauriPresenceSigner.sign("mc-launch-v1", bytes("a\0b"))).toBe("c2ln");
    expect(invoked).toHaveBeenLastCalledWith("presence_sign", {
      purpose: "mc-launch-v1",
      messageB64: "YQBi",
    });
    for (const [call, error] of [
      () => tauriPresenceSigner.status(),
      () => tauriPresenceSigner.enroll(),
      () => tauriPresenceSigner.sign("mc-enrol-v1", bytes("m")),
    ].map((call, i) => [call, ["mismatch", "cancelled", "OS text"][i]] as const)) {
      invoked.mockRejectedValueOnce(error);
      await expect(call()).rejects.toMatchObject({ code: error === "OS text" ? "failed" : error });
    }
  });

  it("a browser build gets the demo signer; a test can replace it", () => {
    expect(getPresenceSigner().demo).toBe(true);
    setPresenceSigner(tauriPresenceSigner);
    expect(getPresenceSigner()).toBe(tauriPresenceSigner);
  });

  it("a release browser build has no demo signer and no demo key (second review item 6)", async () => {
    vi.stubEnv("DEV", false);
    expect(getPresenceSigner()).toBe(unavailablePresenceSigner);
    expect(await unavailablePresenceSigner.status()).toEqual({
      supported: false,
      enrolled_here: false,
      collector_fingerprint: null,
      matches: false,
    });
    await expect(unavailablePresenceSigner.enroll()).rejects.toMatchObject({ code: "not_supported" });
    await expect(unavailablePresenceSigner.sign("mc-launch-v1", bytes("m"))).rejects.toMatchObject({
      code: "not_supported",
    });
    // even a demo signer made by hand can't load the key outside a dev build
    const demo = createDemoPresenceSigner(() => Promise.resolve(DEMO_PRESENCE_FINGERPRINT));
    await expect(demo.enroll()).rejects.toMatchObject({ code: "not_supported" });
  });
});
