import { describe, expect, it, vi } from "vitest";
import { HELLO_GATE_ACTIONS, type HelloGateAction } from "@/api/agents";
import { ApiError } from "@/api/client";
import { expectedText, GATE_SIGNATURE, helloSigner, preparedFor } from "@/test/helloGate";
import {
  approveWithHello,
  HELLO_GATE_PURPOSE,
  HELLO_GATE_SUMMARIES,
  helloGateProblem,
  HelloSummaryError,
} from "./helloGate";
import { PresenceError } from "./presenceSigner";

/* 5.2 AS: the app's half of the Hello gate: prepare, check the sentence is this move's, sign, hand the answer back. */

describe("approveWithHello", () => {
  it.each(HELLO_GATE_ACTIONS.map((a) => [a] as const))(
    "%s: signs id \\0 nonce \\0 sha256(sentence) under mc-settings-v1 and returns the answer",
    async (action) => {
      const { signer, calls } = helloSigner("ok");
      const prepare = vi.fn((a: HelloGateAction) => Promise.resolve(preparedFor(a)));
      const proof = await approveWithHello(action, { prepare, signer });
      expect(prepare).toHaveBeenCalledWith(action);
      expect(calls).toEqual([{ purpose: HELLO_GATE_PURPOSE, text: await expectedText(preparedFor(action)) }]);
      expect(proof).toEqual({
        id: preparedFor(action).id,
        nonce: preparedFor(action).nonce,
        signature: GATE_SIGNATURE,
      });
    },
  );

  it("refuses to sign another move's sentence, or an answer for another action", async () => {
    const { signer, calls } = helloSigner("ok");
    await expect(
      approveWithHello("desk_pair", {
        prepare: () => Promise.resolve(preparedFor("desk_pair", { summary: HELLO_GATE_SUMMARIES.wipe })),
        signer,
      }),
    ).rejects.toBeInstanceOf(HelloSummaryError);
    await expect(
      approveWithHello("wipe", { prepare: () => Promise.resolve(preparedFor("wipe_salt")), signer }),
    ).rejects.toBeInstanceOf(HelloSummaryError);
    expect(calls).toEqual([]);
  });

  it("a Hello no is the signer's refusal, passed on", async () => {
    const { signer } = helloSigner("cancelled");
    await expect(
      approveWithHello("wipe", { prepare: () => Promise.resolve(preparedFor("wipe")), signer }),
    ).rejects.toMatchObject({ code: "cancelled" });
  });

  it("uses the backend's fixed sentences, word for word", () => {
    expect(Object.keys(HELLO_GATE_SUMMARIES).sort()).toEqual([...HELLO_GATE_ACTIONS].sort());
    for (const text of Object.values(HELLO_GATE_SUMMARIES)) expect(text).toMatch(/^[ -~]{1,200}$/);
  });
});

describe("helloGateProblem", () => {
  const refused = "Windows Hello did not approve X. Nothing was changed.";
  it("puts each failure in fixed words", () => {
    expect(helloGateProblem(new PresenceError("cancelled"), refused)).toBe(refused);
    expect(helloGateProblem(new PresenceError("failed"), refused)).toBe(refused);
    expect(helloGateProblem(new PresenceError("mismatch"), refused)).toMatch(
      /not the one the collector trusts/,
    );
    expect(helloGateProblem(new PresenceError("not_supported"), refused)).toMatch(/not available here/);
    expect(helloGateProblem(new PresenceError("not_enrolled"), refused)).toMatch(/not available here/);
    expect(helloGateProblem(new HelloSummaryError(), refused)).toMatch(/something else/);
    expect(helloGateProblem(new ApiError(503, "x", "presence unavailable"), refused)).toMatch(
      /enrol the Hello key/,
    );
    expect(helloGateProblem(new ApiError(403, "x", "hello required"), refused)).toMatch(/not accepted/);
    expect(helloGateProblem(new ApiError(403, "x", "proof refused"), refused)).toMatch(/not accepted/);
    expect(helloGateProblem(new ApiError(409, "x", "unknown change"), refused)).toMatch(
      /expired or was already used/,
    );
    expect(helloGateProblem(new ApiError(409, "x", "expired"), refused)).toMatch(
      /expired or was already used/,
    );
    expect(helloGateProblem(new ApiError(503, "x", "too many pending"), refused)).toMatch(
      /Too many approvals/,
    );
  });

  it("leaves every other failure to the caller's own words", () => {
    expect(helloGateProblem(new ApiError(503, "x", "collector down"), refused)).toBeNull();
    expect(helloGateProblem(new Error("x"), refused)).toBeNull();
  });
});
