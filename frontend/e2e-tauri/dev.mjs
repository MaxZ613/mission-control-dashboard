// One `pnpm tauri dev` run on a slot's ports (brief S §4 and §5): Vite's port, devUrl and the backend's dev origins
// must line up. It starts the dev app with the slot override, then checks, through the DevTools protocol, that the
// page (origin = the Vite URL) can call get_api_base and fetch /api/health from the backend.
//
//   VITE_PORT=5177 node e2e-tauri/dev.mjs          (default port 5173)
//
// The override this script passes is the one to use by hand:
//   pnpm tauri dev --config '{"build":{"devUrl":"http://127.0.0.1:5177","beforeDevCommand":"pnpm exec vite --port 5177 --strictPort"}}'
import { spawn } from "node:child_process";
import http from "node:http";
import path from "node:path";
import {
  alive,
  backendTree,
  closeMainWindow,
  connectCdp,
  descendants,
  freePort,
  frontendDir,
  killTree,
  processTable,
  sleep,
  until,
} from "./lib.mjs";

const vitePort = Number(process.env.VITE_PORT ?? 5173);
const devUrl = `http://127.0.0.1:${vitePort}`;
const config = JSON.stringify({
  build: { devUrl, beforeDevCommand: `pnpm exec vite --port ${vitePort} --strictPort` },
});

const results = [];
function record(name, ok, detail = "") {
  results.push(ok);
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
}

/** A GET to the backend with an explicit Origin header; resolves to the status and the CORS allow-origin header. */
function getWithOrigin(base, origin) {
  return new Promise((resolve, reject) => {
    http
      .get(`${base}/api/health`, { headers: { Origin: origin } }, (res) => {
        res.resume();
        resolve({ status: res.statusCode, allow: res.headers["access-control-allow-origin"] });
      })
      .on("error", reject);
  });
}

const debugPort = await freePort();
const tauriCli = path.join(frontendDir, "node_modules", "@tauri-apps", "cli", "tauri.js");
const dev = spawn(process.execPath, [tauriCli, "dev", "--config", config], {
  cwd: frontendDir,
  env: {
    ...process.env,
    DASHBOARD_BACKEND: "demo",
    DASHBOARD_MULTI_INSTANCE: "1",
    VITE_PORT: String(vitePort),
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}`,
  },
  stdio: "ignore",
});
let appPid = null;
try {
  const cdp = await connectCdp(debugPort, `127.0.0.1:${vitePort}`, 240_000);
  record(
    "the window loads the Vite URL of this slot",
    (await cdp.evaluate("location.origin")) === devUrl,
    await cdp.evaluate("location.origin"),
  );

  const base = await cdp.invoke("get_api_base");
  record(
    "get_api_base works in dev (IPC without a CSP)",
    /^http:\/\/127\.0\.0\.1:\d+$/.test(base.ok ?? ""),
    base.ok ?? base.err,
  );
  const health = await cdp
    .evaluate(
      `(async () => { const r = await fetch(${JSON.stringify(base.ok)} + "/api/health"); return r.status; })()`,
    )
    .catch((e) => String(e));
  record(
    "fetch /api/health from the dev origin: 200 (dev origins set from devUrl)",
    health === 200,
    String(health),
  );

  // The two loopback spellings of the slot's port are allowed, another slot's port is not.
  const localhost = await getWithOrigin(base.ok, `http://localhost:${vitePort}`);
  record(
    "Origin http://localhost:<slot port> is allowed",
    localhost.status === 200 && localhost.allow === `http://localhost:${vitePort}`,
    JSON.stringify(localhost),
  );
  const other = await getWithOrigin(base.ok, `http://127.0.0.1:${vitePort + 1}`);
  record("an Origin on another port is refused (403)", other.status === 403, JSON.stringify(other));

  const table = processTable();
  const devRow = table.find((p) => p.ProcessId === dev.pid);
  const app = table.find(
    (p) => p.Name === "mission-control.exe" && descendants(table, devRow).has(p.ProcessId),
  );
  appPid = app?.ProcessId ?? null;
  record("found the dev app under the tauri CLI", appPid !== null);
  const tree = appPid ? backendTree(appPid) : { pids: [] };
  record("the backend is a child of the dev app", tree.pids.length >= 1);

  cdp.close();
  if (appPid) closeMainWindow(appPid);
  const closed = await until(() => appPid === null || !alive(appPid), 10_000, 100);
  record(
    "closing the dev window stops the app and the backend tree",
    closed !== null && tree.pids.every((p) => !alive(p)),
  );
  await sleep(500);
} catch (e) {
  record("the dev run completed", false, String(e));
} finally {
  killTree(dev.pid); // the CLI, vite and anything left, by PID tree
}
const free = await getWithOrigin(`http://127.0.0.1:${vitePort}`, "http://x.invalid").then(
  () => false,
  () => true,
);
record(`nothing listens on ${vitePort} afterwards`, free);
console.log(`\n${results.filter(Boolean).length}/${results.length} checks passed`);
process.exit(results.every(Boolean) ? 0 : 1);
