import net from "node:net";
import { expect, test } from "@playwright/test";
import { ONE_SHOT } from "./helpers/app";

// HC-flake (b): the e2e's calls to the demo server go through Playwright's request contexts, which keep sockets alive,
// and uvicorn closes a socket idle for its timeout_keep_alive (5 s). A call that reuses a socket just as uvicorn closes it
// fails with "socket hang up (ECONNRESET)" (agents-alerts: openApp's PUT, then the raise about 5 s later). Here a server
// that answers the first request on a socket and resets the socket when a second request arrives on it plays that moment
// every time (and, like uvicorn, closes the socket after answering a request that says `Connection: close`), so both
// cases are deterministic: a reused socket fails, ONE_SHOT on one call does not help after a plain one, and ONE_SHOT on
// every call (helpers/app.ts) never reuses a socket. Measured against a
// real uvicorn app with its default 5 s keep-alive, idle gaps of 4.90-5.10 s: 7 of 82 reuses failed with ECONNRESET,
// 0 of 82 with `Connection: close` (docs/briefs/s4-hc-flake-report.md).

/** Answers one request per socket with a keep-alive 200; a second request on the same socket gets a TCP reset. */
async function resetOnReuse(): Promise<{ url: string; sockets: () => number; close: () => Promise<void> }> {
  let sockets = 0;
  const server = net.createServer((socket) => {
    sockets += 1;
    let buffered = "";
    let answered = 0;
    socket.on("data", (chunk) => {
      buffered += chunk.toString("latin1");
      while (buffered.includes("\r\n\r\n")) {
        const end = buffered.indexOf("\r\n\r\n");
        const head = buffered.slice(0, end).toLowerCase();
        buffered = buffered.slice(end + 4); // the test's requests carry no body
        if (answered > 0) {
          socket.resetAndDestroy(); // what a reuse meets when the server closed the idle socket at that moment
          return;
        }
        answered += 1;
        if (/\r\nconnection: *close\r?(\n|$)/.test(`${head}\n`)) {
          // as uvicorn (and any HTTP/1.1 server) does for a request that asks for it: answer, then close
          socket.end("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok");
          return;
        }
        socket.write("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok");
      }
    });
    socket.on("error", () => undefined);
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address() as net.AddressInfo;
  return {
    url: `http://127.0.0.1:${String(address.port)}/api/demo/agents/raise`,
    sockets: () => sockets,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => {
          resolve();
        });
      }),
  };
}

test("a demo call that reuses a kept-alive socket the server is closing fails with ECONNRESET", async ({
  request,
}) => {
  const server = await resetOnReuse();
  try {
    expect((await request.post(server.url)).ok()).toBe(true);
    await expect(request.post(server.url)).rejects.toThrow(/ECONNRESET|socket hang up/);
    expect(server.sockets()).toBe(1); // the second call went out on the first call's socket
  } finally {
    await server.close();
  }
});

test("ONE_SHOT on one call does not protect it from a socket a plain call left open (so every call carries it)", async ({
  request,
}) => {
  const server = await resetOnReuse();
  try {
    expect((await request.post(server.url)).ok()).toBe(true);
    await expect(request.post(server.url, { headers: ONE_SHOT })).rejects.toThrow(
      /ECONNRESET|socket hang up/,
    );
  } finally {
    await server.close();
  }
});

test("with ONE_SHOT every demo call has its own socket, so none meets that close", async ({ request }) => {
  const server = await resetOnReuse();
  try {
    for (let n = 0; n < 3; n += 1)
      expect((await request.post(server.url, { headers: ONE_SHOT })).ok()).toBe(true);
    expect(server.sockets()).toBe(3);
  } finally {
    await server.close();
  }
});
