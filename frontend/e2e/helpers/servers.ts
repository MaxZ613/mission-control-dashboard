import { spawn, type ChildProcess } from "node:child_process";
import net from "node:net";
import path from "node:path";
import { demoServerEnv, findPython, frontendDir, killTree, repoRoot, viteEnv } from "../../scripts/lib.mjs";

/** A free loopback port (found by binding port 0 and letting go; the tiny race is accepted for a test). */
export function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address() as net.AddressInfo;
      server.close(() => {
        resolve(port);
      });
    });
  });
}

async function waitFor(url: string, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    try {
      if ((await fetch(url)).ok) return;
    } catch {
      /* not up yet */
    }
    if (Date.now() > deadline) throw new Error(`${url} did not come up within ${String(timeoutMs)} ms`);
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}

export interface Stack {
  /** The page's URL (a Vite dev server wired to this stack's demo server). */
  url: string;
  stop: () => Promise<void>;
  /** Kills the demo server's process tree (by PID) and leaves Vite up: the page then sees a backend that is gone. */
  killBackend: () => void;
}

/**
 * A second demo server in `scenario` (`stale`, `unavailable`, ...) plus its own Vite dev server pointed at it, both on
 * free ports, for a test that needs another backend state than the shared one: the page's API base is fixed at Vite's
 * start (`VITE_API_BASE`), so the page must come from a Vite wired to that server. Stop with `stop()`: it ends the demo
 * server by stdin EOF, then kills both process trees by PID (never by image name).
 */
export async function startStack(scenario: string): Promise<Stack> {
  const [demoPort, vitePort] = [await freePort(), await freePort()];
  const ports = { demoPort, vitePort };
  const demo: ChildProcess = spawn(findPython().path, ["tools/demo_server.py", "--exit-on-stdin-eof"], {
    cwd: repoRoot,
    env: { ...demoServerEnv(ports), DEMO_SCENARIO: scenario },
    stdio: ["pipe", "ignore", "ignore"],
    windowsHide: true,
  });
  const vite: ChildProcess = spawn(
    process.execPath,
    [path.join(frontendDir, "node_modules", "vite", "bin", "vite.js")],
    { cwd: frontendDir, env: viteEnv(ports), stdio: "ignore", windowsHide: true },
  );
  const stop = async () => {
    killTree(vite.pid);
    demo.stdin?.end();
    await new Promise<void>((resolve) => {
      const timer = setTimeout(resolve, 6000);
      demo.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    killTree(demo.pid); // the venv python.exe is a launcher: leave nothing behind
  };
  try {
    await waitFor(`http://127.0.0.1:${String(demoPort)}/api/health`, 60_000);
    await waitFor(`http://localhost:${String(vitePort)}/`, 60_000);
  } catch (error) {
    await stop();
    throw error;
  }
  return {
    url: `http://localhost:${String(vitePort)}`,
    stop,
    killBackend: () => {
      killTree(demo.pid);
    },
  };
}
