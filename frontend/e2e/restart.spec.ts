import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { expect, test, type Locator } from "@playwright/test";
import { demoServerEnv, findPython, killTree, ports, repoRoot } from "../scripts/lib.mjs";

// Runs in its own Playwright project after every other spec (playwright.config.ts): it kills the shared demo server
// and stops its replacement at the end, so nothing may run after it (F3 review, merge fix).
test.describe.configure({ mode: "serial" });

const p = ports();

/** The newest version the read-out shows for `key`, or null while it shows none. */
async function version(readout: Locator, key: string): Promise<number | null> {
  const text = (await readout.textContent()) ?? "";
  const match = new RegExp(`^${key} v(\\d+) ok$`, "m").exec(text);
  return match?.[1] === undefined ? null : Number(match[1]);
}

/** PID of whatever listens on 127.0.0.1:port (the demo server's Python), or undefined. */
function listenerPid(port: number): number | undefined {
  if (process.platform === "win32") {
    const out = execFileSync("netstat", ["-ano", "-p", "tcp"], { encoding: "utf8" });
    for (const line of out.split(/\r?\n/)) {
      const cols = line.trim().split(/\s+/);
      if (cols[0] === "TCP" && cols[1]?.endsWith(`:${String(port)}`) === true && cols[3] === "LISTENING") {
        return Number(cols[4]);
      }
    }
    return undefined;
  }
  const out = execFileSync("lsof", ["-ti", `tcp:${String(port)}`, "-sTCP:LISTEN"], { encoding: "utf8" });
  const pid = Number(out.split("\n")[0]);
  return Number.isNaN(pid) ? undefined : pid;
}

let replacement: ChildProcess | undefined;

test.afterAll(async () => {
  // The restarted demo server is ours to stop (Playwright only knows the one it started): stdin EOF, then the tree.
  const child = replacement;
  if (child?.pid === undefined) return;
  child.stdin?.end();
  await new Promise<void>((resolve) => {
    const timer = setTimeout(() => {
      if (child.pid !== undefined) killTree(child.pid);
      resolve();
    }, 8000);
    child.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
});

test("a restarted backend is picked up again: down or connecting, then open, with fresh versions", async ({
  page,
}) => {
  await page.goto("/?debug=stream");
  const readout = page.getByTestId("stream-debug");
  await expect(readout).toContainText("stream open");
  await expect.poll(() => version(readout, "system")).toBeGreaterThanOrEqual(1);

  const pid = listenerPid(p.demoPort);
  expect(pid, "something must listen on the demo port").toBeDefined();
  killTree(pid);
  await expect(readout).toContainText(/stream (down|connecting)/, { timeout: 15_000 });

  replacement = spawn(findPython().path, ["tools/demo_server.py", "--exit-on-stdin-eof"], {
    cwd: repoRoot,
    env: demoServerEnv(p),
    stdio: ["pipe", "ignore", "ignore"],
    windowsHide: true,
  });
  // The browser retries every 5 s; the store accepts the new connection's low versions as a fresh snapshot.
  await expect(readout).toContainText("stream open", { timeout: 45_000 });
  await expect.poll(() => version(readout, "system"), { timeout: 15_000 }).not.toBeNull();
  const afterRestart = (await version(readout, "system")) ?? 0;
  await expect.poll(() => version(readout, "system"), { timeout: 10_000 }).toBeGreaterThan(afterRestart);
});
