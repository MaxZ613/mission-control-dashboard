import { QueryClient } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { ApiError } from "@/api/client";
import { addTask, editTask, removeTask, taskPath, type TaskFields } from "@/api/deadlineActions";
import type { Deadlines } from "@/api/schemas";
import { server } from "@/test/server";

const BASE = "http://127.0.0.1:8000";
const body = loadCapture("ok").routes["/api/deadlines"]?.body as unknown as Deadlines;
const FIELDS: TaskFields = {
  name: "New",
  alias: "N",
  start: "2026-11-20T09:00",
  deadline: "2026-11-21T09:00",
};
const fresh = { ...body, tasks: body.tasks.slice(1) };

interface Seen {
  method: string;
  url: string;
  body: unknown;
  type: string | null;
}

function capture(answer: () => Response): Seen[] {
  const seen: Seen[] = [];
  const handle = async ({ request }: { request: Request }) => {
    const text = await request.text();
    seen.push({
      method: request.method,
      url: request.url,
      body: text === "" ? null : (JSON.parse(text) as unknown),
      type: request.headers.get("content-type"),
    });
    return answer();
  };
  server.use(
    http.post(`${BASE}/api/deadlines`, handle),
    http.put(`${BASE}/api/deadlines/:id`, handle),
    http.delete(`${BASE}/api/deadlines/:id`, handle),
  );
  return seen;
}

function clientWithOldData(): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["deadlines"], body);
  return client;
}

describe("deadline writes: add, edit and remove", () => {
  it("send POST, PUT and DELETE with the fields as JSON and the id encoded in the path", async () => {
    const seen = capture(() => HttpResponse.json({ ...fresh, id: "abc123def456" }));
    const client = clientWithOldData();
    await addTask(client, FIELDS);
    await editTask(client, "a/b", FIELDS);
    await removeTask(client, "x-2");
    expect(seen.map((s) => [s.method, s.url, s.body])).toEqual([
      ["POST", `${BASE}/api/deadlines`, FIELDS],
      ["PUT", `${BASE}/api/deadlines/a%2Fb`, FIELDS],
      ["DELETE", `${BASE}/api/deadlines/x-2`, null],
    ]);
    expect(seen[0]?.type).toBe("application/json");
    expect(taskPath("a b")).toBe("/api/deadlines/a%20b");
  });

  it.each([
    ["add", (c: QueryClient) => addTask(c, FIELDS)],
    ["edit", (c: QueryClient) => editTask(c, "t1", FIELDS)],
    ["remove", (c: QueryClient) => removeTask(c, "t1")],
  ] as const)(
    "%s puts the answer into the deadlines query at once and returns it with its id",
    async (_, run) => {
      capture(() => HttpResponse.json({ ...fresh, id: "abc123def456" }));
      const client = clientWithOldData();
      const answer = await run(client);
      expect(answer.id).toBe("abc123def456");
      expect(client.getQueryData<Deadlines>(["deadlines"])?.tasks).toHaveLength(fresh.tasks.length);
    },
  );

  it("cancels a poll in flight first, so an older answer cannot land on top", async () => {
    capture(() => HttpResponse.json(fresh));
    const client = clientWithOldData();
    let aborted = false;
    const poll = client
      .query({
        queryKey: ["deadlines"],
        staleTime: 0,
        queryFn: ({ signal }) =>
          new Promise<Deadlines>((resolve) => {
            signal.addEventListener("abort", () => {
              aborted = true;
            });
            setTimeout(() => {
              resolve(body);
            }, 50);
          }),
      })
      .catch(() => undefined); // the cancelled poll rejects; that is the point
    await removeTask(client, "t1");
    await poll;
    expect(aborted).toBe(true);
    expect(client.getQueryData<Deadlines>(["deadlines"])?.tasks).toHaveLength(fresh.tasks.length);
  });

  it("rejects with the backend's error and leaves the query alone", async () => {
    capture(() =>
      HttpResponse.json({ detail: { message: "invalid task", error: "invalid name" } }, { status: 422 }),
    );
    const client = clientWithOldData();
    const failure = await addTask(client, FIELDS).catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(ApiError);
    expect((failure as ApiError).status).toBe(422);
    expect((failure as ApiError).error).toBe("invalid name");
    expect(client.getQueryData(["deadlines"])).toBe(body);
  });
});
