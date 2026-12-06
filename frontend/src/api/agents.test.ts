import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import vectors from "../../src-tauri/src/signing_vectors.json";
import {
  agentsHandlers,
  AGENTS_BASE,
  DETAIL_DESKTOP_ID,
  DETAIL_RUN_ID,
  healthBody,
  liveBody,
  run,
  runDetailBody,
  runDetailHandler,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import {
  agentsHealthSchema,
  agentsPath,
  fetchAgents,
  fetchRunDetail,
  openAgentsNotices,
  runDetailSchema,
  signedRequest,
  streamTicket,
  UNVERIFIED,
  wipeAgents,
  type NoticeSource,
} from "./agents";
import {
  createHmacSigner,
  DEMO_KEY_HEX,
  nonceOf,
  setAgentsSigner,
  sha256Hex,
  type AgentsSigner,
} from "./agentsSigner";
import { ApiError } from "./client";

afterEach(() => {
  setAgentsSigner(null);
});

const KEYS = vectors.keys as Record<string, string>;
/** 5.2 AS: a Hello answer, shape only (the collector checks it; these tests stand in for the backend). */
const HELLO = { id: "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", nonce: "a".repeat(32), signature: "QUFBQQ==" };

describe("the browser signer matches the Python API hop (signing_vectors.json, shared with the Rust tests)", () => {
  it.each(vectors.cases.map((c, i) => [i, c] as const))(
    "case %i signs and verifies like Python",
    async (_i, c) => {
      const key = KEYS[c.key] ?? "";
      const signer = createHmacSigner(key, { now: () => c.ts_ms, nonce: () => c.nonce });
      expect(await signer.sign(c.method as "GET" | "POST", c.path, c.body_sha256)).toBe(c.header);
      expect(await signer.verify(c.nonce, c.status, c.response_body_sha256, c.proof)).toBe(true);
      expect(await signer.verify(c.nonce, 401, c.response_body_sha256, c.proof_if_401)).toBe(true);
      // the proof binds the status, the body and the nonce
      expect(
        await signer.verify(c.nonce, c.status === 200 ? 201 : 200, c.response_body_sha256, c.proof),
      ).toBe(false);
      expect(
        await signer.verify(
          c.nonce,
          c.status,
          c.body_sha256 === c.response_body_sha256 ? "0".repeat(64) : c.body_sha256,
          c.proof,
        ),
      ).toBe(false);
      expect(await signer.verify("f".repeat(32), c.status, c.response_body_sha256, c.proof)).toBe(false);
      expect(await signer.verify(c.nonce, c.status, c.response_body_sha256, c.proof.toUpperCase())).toBe(
        false,
      );
      expect(await signer.verify(c.nonce, c.status, c.response_body_sha256, "zz")).toBe(false);
    },
  );

  it("uses the demo key in a browser, the same bytes as the Python DEMO_KEY", () => {
    expect(KEYS["demo"]).toBe(DEMO_KEY_HEX);
  });

  it("a fresh nonce per request, 32 hex, and a 13-digit millisecond timestamp", async () => {
    const signer = createHmacSigner(DEMO_KEY_HEX);
    const a = await signer.sign("GET", "/api/agents/live", await sha256Hex(""));
    const b = await signer.sign("GET", "/api/agents/live", await sha256Hex(""));
    expect(a).toMatch(/^v1\.\d{13}\.[0-9a-f]{32}\.[0-9a-f]{64}$/);
    expect(nonceOf(a)).not.toBe(nonceOf(b));
    expect(nonceOf("v1.1.zz.x")).toBeNull();
    expect(nonceOf("nope")).toBeNull();
  });
});

describe("signedRequest", () => {
  it("signs the method, the raw path with its query and the body hash, and returns the verified body", async () => {
    const seen: { header: string | null; authorization: string | null }[] = [];
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/live`, async ({ request }) => {
        const header = request.headers.get("X-MC-Auth") ?? "";
        seen.push({ header, authorization: request.headers.get("Authorization") });
        const parts = header.split(".");
        // re-sign what the server would check: the path includes the query
        const again = await createHmacSigner(DEMO_KEY_HEX, {
          now: () => Number(parts[1]),
          nonce: () => parts[2] ?? "",
        }).sign("GET", "/api/agents/live?privacy=semi", await sha256Hex(""));
        if (again !== header) return new HttpResponse(null, { status: 401 });
        return signedJson(request, liveBody([run()]));
      }),
    );
    const body = await fetchAgents("agents-live", "semi");
    expect(body.groups).toHaveLength(1);
    expect(seen).toHaveLength(1);
    expect(seen[0]?.authorization).toBeNull(); // no Authorization header of any kind
  });

  it("puts the privacy level in the path of the private routes only", () => {
    expect(agentsPath("agents-live", "full")).toBe("/api/agents/live?privacy=full");
    expect(agentsPath("agents-usage", "off")).toBe("/api/agents/usage?privacy=off");
    expect(agentsPath("agents-health", "full")).toBe("/api/agents/health");
  });

  it.each(["no-proof", "wrong-proof", "body-changed"] as const)(
    "an answer with %s is refused before it is parsed",
    async (tamper) => {
      server.use(...agentsHandlers({ health: healthBody(), tamper }));
      const error = await signedRequest("GET", "/api/agents/health", agentsHealthSchema).catch(
        (e: unknown) => e,
      );
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).error).toBe(UNVERIFIED);
    },
  );

  it("a proof made for another request (a replayed answer) is refused", async () => {
    let first: { body: string; proof: string | null } | null = null;
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, async ({ request }) => {
        if (first === null) {
          const answer = await signedJson(request, healthBody());
          first = { body: await answer.clone().text(), proof: answer.headers.get("X-MC-Auth-Response") };
          return answer;
        }
        return new HttpResponse(first.body, {
          headers: { "Content-Type": "application/json", "X-MC-Auth-Response": first.proof ?? "" },
        });
      }),
    );
    await signedRequest("GET", "/api/agents/health", agentsHealthSchema);
    const error = await signedRequest("GET", "/api/agents/health", agentsHealthSchema).catch(
      (e: unknown) => e,
    );
    expect((error as ApiError).error).toBe(UNVERIFIED);
  });

  it("a 401 is 'unauthorized' (it has no proof: there is no request to bind it to)", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, () => new HttpResponse('{"detail":"x"}', { status: 401 })),
    );
    const error = await signedRequest("GET", "/api/agents/health", agentsHealthSchema).catch(
      (e: unknown) => e,
    );
    expect(error).toMatchObject({ status: 401, error: "unauthorized" });
  });

  it("a signed error keeps the app's error shape; an unsigned one is unverified", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/wipe`, ({ request }) =>
        signedJson(
          request,
          { detail: { error: "collector down", message: "the collector is not running" } },
          503,
        ),
      ),
    );
    await expect(wipeAgents(false, HELLO)).rejects.toMatchObject({ status: 503, error: "collector down" });
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/wipe`, () =>
        HttpResponse.json({ ok: true, salt_reset: false, events_before: 3 }),
      ),
    );
    await expect(wipeAgents(false, HELLO)).rejects.toMatchObject({ error: UNVERIFIED });
  });

  it("the wipe sends exactly {include_salt, hello} and its body hash is signed", async () => {
    const seen: string[] = [];
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/wipe`, async ({ request }) => {
        const text = await request.clone().text();
        seen.push(text);
        const parts = (request.headers.get("X-MC-Auth") ?? "").split(".");
        const again = await createHmacSigner(DEMO_KEY_HEX, {
          now: () => Number(parts[1]),
          nonce: () => parts[2] ?? "",
        }).sign("POST", "/api/agents/wipe", await sha256Hex(text));
        if (again !== request.headers.get("X-MC-Auth")) return new HttpResponse(null, { status: 401 });
        return signedJson(request, {
          ok: true,
          salt_reset: (JSON.parse(text) as { include_salt?: unknown }).include_salt === true,
          events_before: 9,
        });
      }),
    );
    expect(await wipeAgents(true, HELLO)).toEqual({ ok: true, salt_reset: true, events_before: 9 });
    expect(seen).toEqual([`{"include_salt":true,"hello":${JSON.stringify(HELLO)}}`]); // 5.2 AS: the Hello answer
  });

  it("a signer that fails (no app secret in Tauri) is 'no signer', and nothing is sent", async () => {
    const asked = vi.fn();
    server.use(http.get(`${AGENTS_BASE}/api/agents/health`, () => (asked(), HttpResponse.json({}))));
    const broken: AgentsSigner = {
      sign: () => Promise.reject(new Error("missing")),
      verify: () => Promise.resolve(true),
    };
    setAgentsSigner(broken);
    await expect(signedRequest("GET", "/api/agents/health", agentsHealthSchema)).rejects.toMatchObject({
      error: "no signer",
    });
    expect(asked).not.toHaveBeenCalled();
  });

  it("a verified answer of the wrong shape is 'unexpected response'", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => signedJson(request, { nope: 1 })),
    );
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    await expect(signedRequest("GET", "/api/agents/health", agentsHealthSchema)).rejects.toMatchObject({
      error: "unexpected response",
    });
  });

  it("refuses a path outside the agents API (the signer is for it only)", async () => {
    await expect(signedRequest("GET", "/api/health", agentsHealthSchema)).rejects.toThrow(/agents API only/);
  });

  it("the stream ticket is a signed POST with an empty object", async () => {
    let text: string | null = null;
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/stream-ticket`, async ({ request }) => {
        text = await request.clone().text();
        return signedJson(request, { ticket: "b".repeat(32), expires_in_s: 30, path: "/api/agents/stream" });
      }),
    );
    expect(await streamTicket()).toBe("b".repeat(32));
    expect(text).toBe("{}");
  });
});

class Notices implements NoticeSource {
  static made: Notices[] = [];
  listeners = new Map<string, (event: Event) => void>();
  closed = false;
  constructor(readonly url: string) {
    Notices.made.push(this);
  }
  addEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.set(type, listener);
  }
  close(): void {
    this.closed = true;
  }
  emit(type: string): void {
    this.listeners.get(type)?.(new Event(type));
  }
}

describe("openAgentsNotices", () => {
  afterEach(() => {
    Notices.made = [];
    vi.useRealTimers();
  });

  it("opens the stream with a fresh ticket, calls back on each notice, and a new ticket after an error", async () => {
    vi.useFakeTimers();
    let n = 0;
    const getTicket = vi.fn(() => Promise.resolve(String(++n).padStart(32, "0")));
    const onNotice = vi.fn();
    const stop = openAgentsNotices({ onNotice, EventSource: Notices, getTicket, retryMs: 100 });
    await vi.advanceTimersByTimeAsync(0);
    expect(Notices.made).toHaveLength(1);
    expect(Notices.made[0]?.url).toBe(`${AGENTS_BASE}/api/agents/stream?ticket=${"0".repeat(31)}1`);
    Notices.made[0]?.emit("agents");
    expect(onNotice).toHaveBeenCalledTimes(1);

    Notices.made[0]?.emit("error");
    expect(Notices.made[0]?.closed).toBe(true); // never the browser's own retry with a spent ticket
    await vi.advanceTimersByTimeAsync(99);
    expect(getTicket).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(getTicket).toHaveBeenCalledTimes(2);
    expect(Notices.made[1]?.url).toContain(`${"0".repeat(31)}2`);
    stop();
    expect(Notices.made[1]?.closed).toBe(true);
  });

  it("a failed ticket backs off (doubling, at most 60 s) and stop ends it", async () => {
    vi.useFakeTimers();
    const getTicket = vi.fn(() => Promise.reject(new Error("down")));
    const stop = openAgentsNotices({ onNotice: vi.fn(), EventSource: Notices, getTicket, retryMs: 100 });
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(100);
    await vi.advanceTimersByTimeAsync(200);
    await vi.advanceTimersByTimeAsync(400);
    expect(getTicket).toHaveBeenCalledTimes(4);
    stop();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(getTicket).toHaveBeenCalledTimes(4);
    expect(Notices.made).toHaveLength(0);
  });

  it("stopped while the ticket is on its way: no stream is opened", async () => {
    let resolve: (value: string) => void = () => undefined;
    const getTicket = () => new Promise<string>((r) => (resolve = r));
    const stop = openAgentsNotices({ onNotice: vi.fn(), EventSource: Notices, getTicket });
    stop();
    resolve("c".repeat(32));
    await Promise.resolve();
    await Promise.resolve();
    expect(Notices.made).toHaveLength(0);
  });

  it("without EventSource (jsdom, an old webview) it does nothing, and asks for no ticket", async () => {
    const getTicket = vi.fn(() => Promise.resolve("d".repeat(32)));
    const stop = openAgentsNotices({ onNotice: vi.fn(), getTicket });
    await Promise.resolve();
    expect(getTicket).not.toHaveBeenCalled();
    stop();
  });
});

describe("fetchRunDetail (B6a)", () => {
  it("asks for the run at the privacy level, signed, and parses the answer", async () => {
    const seen: string[] = [];
    server.use(runDetailHandler(() => runDetailBody(), seen));
    const body = await fetchRunDetail(DETAIL_RUN_ID, "semi");
    expect(seen).toEqual([`/api/agents/run?id=${DETAIL_RUN_ID}&privacy=semi`]);
    expect(body.run.desktop_id).toBe(DETAIL_DESKTOP_ID);
    expect(body.tools).toHaveLength(3);
  });

  it.each([
    "",
    "r-main",
    "../health",
    `${DETAIL_RUN_ID}&privacy=off`,
    DETAIL_RUN_ID.toUpperCase(),
    ` ${DETAIL_RUN_ID}`,
  ])("refuses %j before anything is signed or sent", async (id) => {
    const seen: string[] = [];
    server.use(runDetailHandler(() => runDetailBody(), seen));
    await expect(fetchRunDetail(id, "off")).rejects.toMatchObject({ status: 404, error: "not found" });
    expect(seen).toEqual([]);
  });

  it("the server's not found is the same ApiError", async () => {
    server.use(runDetailHandler(() => null));
    await expect(fetchRunDetail(DETAIL_RUN_ID, "off")).rejects.toMatchObject({
      status: 404,
      error: "not found",
    });
  });

  // A desktop id of the wrong shape is kept as live keeps it (the Open button checks the shape and hides itself), so
  // one odd field does not lose the whole detail; an over-long one, free-text enum words or too many rows do.
  it("the schema refuses an over-long desktop id, free text for a decision, an unknown privacy and over 50 rows", () => {
    const good = runDetailBody();
    expect(runDetailSchema.safeParse(good).success).toBe(true);
    expect(runDetailSchema.safeParse({ ...good, run: { ...good.run, desktop_id: "local_x" } }).success).toBe(
      true,
    );
    const long = `local_${"a".repeat(60)}`;
    expect(runDetailSchema.safeParse({ ...good, run: { ...good.run, desktop_id: long } }).success).toBe(
      false,
    );
    const approval = { ...good.approvals[0], decision: "Allowed by rule X" };
    expect(runDetailSchema.safeParse({ ...good, approvals: [approval] }).success).toBe(false);
    expect(runDetailSchema.safeParse({ ...good, privacy: "none" }).success).toBe(false);
    const many = Array.from({ length: 51 }, () => good.transitions[0]);
    expect(runDetailSchema.safeParse({ ...good, transitions: many }).success).toBe(false);
  });
});
