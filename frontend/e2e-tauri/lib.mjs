// Shared helpers of the Tauri end-to-end scripts: PID-based process control and a tiny DevTools-protocol client.
// Nothing here kills by image name: only `taskkill /PID`.
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import net from "node:net";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { backendTreeFrom, descendants, parseProcessJson } from "./tree.mjs";

export const frontendDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
export const exe = path.join(frontendDir, "src-tauri", "target", "debug", "mission-control.exe");

export async function until(fn, timeoutMs, stepMs = 100) {
  const end = Date.now() + timeoutMs;
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() >= end) return null;
    await sleep(stepMs);
  }
}

export function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
    server.on("error", reject);
  });
}

// ---- processes, by PID only -------------------------------------------------------------------------------------

export function processTable() {
  const out = spawnSync(
    "powershell",
    [
      "-NoProfile",
      "-Command",
      "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine,@{n='Created';e={ if ($_.CreationDate) { ([DateTimeOffset]$_.CreationDate).ToUnixTimeMilliseconds() } else { $null } }} | ConvertTo-Json -Compress",
    ],
    { encoding: "utf8", maxBuffer: 64 * 1024 * 1024 },
  );
  return parseProcessJson(out.stdout);
}

/** The backend's process tree of a running app (creation-time filtered; see tree.mjs). */
export function backendTree(appPid) {
  return backendTreeFrom(processTable(), appPid);
}

export function alive(pid) {
  const out = spawnSync("tasklist", ["/FI", `PID eq ${pid}`, "/NH", "/FO", "CSV"], { encoding: "utf8" });
  return out.stdout.includes(`"${pid}"`);
}

/** PIDs (of the given ones) that own a visible top-level window. A console flash would show up here. */
export function pidsWithWindows(pids) {
  const out = spawnSync(
    "powershell",
    [
      "-NoProfile",
      "-Command",
      `Get-Process -Id ${pids.join(",")} -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { $_.Id }`,
    ],
    { encoding: "utf8" },
  );
  return out.stdout.split(/\s+/).filter(Boolean).map(Number);
}

export function killTree(pid) {
  spawnSync("taskkill", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore" });
}

export function killOnly(pid) {
  spawnSync("taskkill", ["/PID", String(pid), "/F"], { stdio: "ignore" });
}

/** Posts WM_CLOSE to the process's main window. Returns what the OS said: "True" (posted), "False" (no window took it), or
 * "" (the process was gone). The soak records it, to tell a close the app ignored from one that never reached it. */
export function closeMainWindow(pid) {
  return spawnSync(
    "powershell",
    [
      "-NoProfile",
      "-Command",
      `$p = Get-Process -Id ${pid} -ErrorAction SilentlyContinue; if ($p) { "$($p.CloseMainWindow()) hwnd=$($p.MainWindowHandle)" }`,
    ],
    { encoding: "utf8" },
  ).stdout.trim();
}

/** Minimizes the process's main window; or reports whether it is minimized (`ShowWindow(6)` / `IsIconic`). */
export function windowMinimized(pid, minimize = false) {
  const script = `Add-Type -Namespace W -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c); [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);'; $p = Get-Process -Id ${pid} -ErrorAction SilentlyContinue; if ($p) { ${minimize ? "[void][W.U]::ShowWindow($p.MainWindowHandle, 6); Start-Sleep -Milliseconds 300;" : ""} [W.U]::IsIconic($p.MainWindowHandle) }`;
  return (
    spawnSync("powershell", ["-NoProfile", "-Command", script], { encoding: "utf8" }).stdout.trim() === "True"
  );
}

// ---- the app and the DevTools protocol --------------------------------------------------------------------------

export class Cdp {
  constructor(ws) {
    this.ws = ws;
    this.nextId = 1;
    this.pending = new Map();
    this.consoleLines = [];
    ws.addEventListener("message", (event) => {
      const msg = JSON.parse(event.data);
      if (msg.id !== undefined) {
        const waiter = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (waiter)
          msg.error ? waiter.reject(new Error(JSON.stringify(msg.error))) : waiter.resolve(msg.result);
      } else if (msg.method === "Log.entryAdded") {
        this.consoleLines.push(`${msg.params.entry.level}: ${msg.params.entry.text}`);
      } else if (msg.method === "Runtime.consoleAPICalled") {
        this.consoleLines.push(
          `${msg.params.type}: ${msg.params.args.map((a) => a.value ?? a.description ?? "").join(" ")}`,
        );
      } else if (msg.method === "Runtime.exceptionThrown") {
        this.consoleLines.push(
          `exception: ${msg.params.exceptionDetails.text} ${msg.params.exceptionDetails.exception?.description ?? ""}`,
        );
      }
    });
  }
  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  /** Evaluates an async expression in the page and returns its value (throws when the page throws). */
  async evaluate(expression) {
    const r = await this.send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails)
      throw new Error(r.exceptionDetails.exception?.description ?? r.exceptionDetails.text);
    return r.result.value;
  }
  /** invoke(): resolves to {ok: value} or {err: message}. */
  invoke(command) {
    return this.evaluate(
      `(async () => { try { return { ok: await window.__TAURI_INTERNALS__.invoke(${JSON.stringify(command)}) }; } catch (e) { return { err: String(e) }; } })()`,
    );
  }
  close() {
    try {
      this.ws.close();
    } catch {
      /* already closed */
    }
  }
}

/** Connects to the app's page over WebView2's remote debugging port and enables the domains the checks read. */
export async function connectCdp(debugPort, urlPart = "", timeoutMs = 30_000) {
  const target = await until(
    async () => {
      try {
        const list = await (await globalThis.fetch(`http://127.0.0.1:${debugPort}/json`)).json();
        return list.find((t) => t.type === "page" && t.url.includes(urlPart));
      } catch {
        return null;
      }
    },
    timeoutMs,
    250,
  );
  if (!target) throw new Error("the webview never showed up on the debugging port");
  const ws = new globalThis.WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", reject, { once: true });
  });
  const cdp = new Cdp(ws);
  await cdp.send("Runtime.enable");
  await cdp.send("Log.enable");
  await until(async () => (await cdp.evaluate("typeof window.__TAURI_INTERNALS__")) === "object", 10_000);
  return cdp;
}
export { descendants, sleep };

/** Freezes processes (NtSuspendProcess) so they cannot react to stdin EOF: only a job object can then end them. */
export function suspendPids(pids) {
  const script = `
Add-Type -Namespace Nt -Name Api -MemberDefinition '[DllImport("ntdll.dll")] public static extern int NtSuspendProcess(System.IntPtr h);'
foreach ($id in @(${pids.join(",")})) { $p = [System.Diagnostics.Process]::GetProcessById($id); [Nt.Api]::NtSuspendProcess($p.Handle) | Out-Null }`;
  spawnSync("powershell", ["-NoProfile", "-Command", script], { stdio: "ignore" });
}

/** The non-client insets of the main window, in pixels: how far the client area starts inside the window's own rectangle
 * (`{ top, left }`), or null when there is no such window. A native caption makes `top` about 31 (the undecorated window measures 1: its border); the custom title bar's
 * window has none, because tao (always) keeps the WS_CAPTION style bit and hides the caption by letting the client area
 * cover the whole window (WM_NCCALCSIZE), so the style bit cannot be used to tell. */
export function windowInsets(pid) {
  const script = `Add-Type -Namespace W -Name G -MemberDefinition '[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, int[] r); [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr h, int[] p);'; $p = Get-Process -Id ${pid} -ErrorAction SilentlyContinue; if ($p -and $p.MainWindowHandle -ne 0) { $r = New-Object int[] 4; $c = New-Object int[] 2; [void][W.G]::GetWindowRect($p.MainWindowHandle, $r); [void][W.G]::ClientToScreen($p.MainWindowHandle, $c); "$($c[0] - $r[0]) $($c[1] - $r[1])" }`;
  const out = spawnSync("powershell", ["-NoProfile", "-Command", script], { encoding: "utf8" }).stdout.trim();
  if (out === "") return null;
  const [left, top] = out.split(" ").map(Number);
  return { left, top };
}

/** A fresh, empty WebView2 profile folder. WebView2 allows one browser-argument set per profile, so a test exe sharing the
 * default profile with a running Mission Control (yours, installed or released) could not open its debugging port. */
const profiles = [];
process.on("exit", () => {
  for (const dir of profiles) rmSync(dir, { recursive: true, force: true, maxRetries: 3 });
});
export function webviewProfile() {
  const dir = mkdtempSync(path.join(tmpdir(), "mc-webview2-"));
  profiles.push(dir);
  return dir;
}
