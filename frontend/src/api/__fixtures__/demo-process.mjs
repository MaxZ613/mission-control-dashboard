/* global fetch */
// Starts and stops tools/demo_server.py for the capture script and the live contract test (never from `verify`).
import { spawn } from "node:child_process";
import net from "node:net";
import { demoServerEnv, findPython, killTree, repoRoot } from "../../../scripts/lib.mjs";

/** A free loopback port (bind to 0, read it, release it). */
export function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = /** @type {net.AddressInfo} */ (server.address());
      server.close(() => {
        resolve(port);
      });
    });
  });
}

export function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Starts the demo server on `port` (default: a free one) with `--exit-on-stdin-eof`, and resolves once /api/health
 * answers. `devOrigin` is allowed as a CORS origin (default http://localhost:<port>, enough for the Origin test).
 * @returns {Promise<{ child: import("node:child_process").ChildProcess, pid: number, port: number, base: string, stop: () => Promise<boolean> }>}
 */
export async function startDemo({ scenario = "ok", port, devPort } = {}) {
  const demoPort = port ?? (await freePort());
  const vitePort = devPort ?? (await freePort());
  const env = { ...demoServerEnv({ vitePort, demoPort }), DEMO_SCENARIO: scenario };
  const child = spawn(findPython().path, ["tools/demo_server.py", "--exit-on-stdin-eof"], {
    cwd: repoRoot,
    env,
    stdio: ["pipe", "ignore", "ignore"],
    windowsHide: true,
  });
  let exited = false;
  child.once("exit", () => {
    exited = true;
  });
  const pid = child.pid;
  if (pid === undefined) throw new Error("the demo server did not start");
  const base = `http://127.0.0.1:${String(demoPort)}`;
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (exited) throw new Error("the demo server exited while starting");
    try {
      if ((await fetch(`${base}/api/health`)).ok) break;
    } catch {
      /* not listening yet */
    }
    await sleep(150);
    if (attempt === 199) {
      killTree(pid);
      throw new Error("the demo server did not answer /api/health in time");
    }
  }

  /** Closes stdin (the graceful stop), waits for the exit, falls back to a tree kill. Resolves true if graceful and gone. */
  async function stop() {
    if (exited) return !pidAlive(pid);
    child.stdin?.end();
    for (let i = 0; i < 100 && !exited; i += 1) await sleep(100);
    const graceful = exited;
    if (!exited) killTree(pid);
    for (let i = 0; i < 30 && pidAlive(pid); i += 1) await sleep(100);
    return graceful && !pidAlive(pid);
  }
  return { child, pid, port: demoPort, base, stop };
}
