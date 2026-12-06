// F5 checks of the RELEASE exe (`pnpm tauri build --no-bundle` first). Not part of `pnpm verify`.
//
//   node e2e-tauri/release.mjs <project-root>
//
// 1. A release exe ignores DASHBOARD_BACKEND=demo and DASHBOARD_DEV_ORIGINS (it runs the real server.py, and an Origin
//    from the dev variable is refused).
// 2. `openExternal`'s Tauri side: the opener capability allows an https URL with a path and a query, refuses javascript:
//    and file: URLs. (A browser may open once for the allowed URL, https://example.com: a reserved domain.)
// It kills only by PID. <project-root> is the folder with server.py (the real data files are only read by the backend).
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import http from "node:http";
import path from "node:path";
import {
  alive,
  closeMainWindow,
  connectCdp,
  freePort,
  frontendDir,
  killTree,
  processTable,
  sleep,
  until,
  webviewProfile,
} from "./lib.mjs";
import { backendTreeFrom } from "./tree.mjs";

const root = process.argv[2];
const exe = path.join(frontendDir, "src-tauri", "target", "release", "mission-control.exe");
if (!root || !existsSync(path.join(root, "server.py"))) {
  console.error("usage: node e2e-tauri/release.mjs <project-root with server.py>");
  process.exit(2);
}
if (!existsSync(exe)) {
  console.error(`missing ${exe}: run "pnpm tauri build --no-bundle" first`);
  process.exit(2);
}

const results = [];
function record(name, ok, detail = "") {
  results.push(ok);
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
}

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
const env = {
  ...process.env,
  DASHBOARD_BACKEND: "demo", // a release build must ignore this
  DASHBOARD_DEV_ORIGINS: "http://localhost:5555", // and this
  DASHBOARD_ROOT: root,
  DASHBOARD_MULTI_INSTANCE: "1",
  WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}`,
  WEBVIEW2_USER_DATA_FOLDER: webviewProfile(),
};
delete env.DASHBOARD_V2_PRUNE;
const child = spawn(exe, [], { env, stdio: "ignore" });
const appPid = child.pid;
let tree = { pids: [], rootPids: [] };
try {
  const cdp = await connectCdp(debugPort, "tauri.localhost");
  const base = await cdp.invoke("get_api_base");
  record("get_api_base resolves", /^http:\/\/127\.0\.0\.1:\d+$/.test(base.ok ?? ""), base.ok ?? base.err);

  const table = processTable();
  tree = backendTreeFrom(table, appPid, /(^|[\\/ "])server\.py/);
  const demo = backendTreeFrom(table, appPid);
  record(
    "the backend is server.py (the real one), although DASHBOARD_BACKEND=demo was set",
    tree.pids.length >= 1 && demo.pids.length === 0,
    `server.py pids ${tree.pids.length}, demo pids ${demo.pids.length}`,
  );

  const fromDev = await getWithOrigin(base.ok, "http://localhost:5555");
  record(
    "an Origin named only by DASHBOARD_DEV_ORIGINS is refused (403)",
    fromDev.status === 403,
    JSON.stringify(fromDev),
  );
  const own = await getWithOrigin(base.ok, "http://tauri.localhost");
  record(
    "the app's own Origin is allowed",
    own.status === 200 && own.allow === "http://tauri.localhost",
    JSON.stringify(own),
  );

  // The plugin command with its argument (cdp.invoke takes a command name only).
  const call = (url) =>
    cdp.evaluate(
      `(async () => { try { await window.__TAURI_INTERNALS__.invoke("plugin:opener|open_url", { url: ${JSON.stringify(url)} }); return { ok: true }; } catch (e) { return { err: String(e).slice(0, 200) }; } })()`,
    );
  for (const url of [
    "javascript:alert(1)",
    "file:///C:/no-such-folder/no-such-file.txt",
    "ftp://example.com/x",
  ]) {
    const r = await call(url);
    record(`the opener refuses ${url.split(":")[0]}:`, r.err !== undefined, r.err ?? "opened!");
  }
  const allowed = await call("https://example.com/a/b?q=1&r=two");
  record(
    "the opener allows an https URL with a path and a query",
    allowed.ok === true,
    allowed.err ?? "ok (a browser tab may have opened)",
  );
  await sleep(500);
  cdp.close();
} catch (e) {
  record("the release run completed", false, String(e));
} finally {
  const treePids = [appPid, ...tree.pids];
  closeMainWindow(appPid);
  const gone = await until(() => treePids.every((p) => !alive(p)), 15_000, 200);
  record("closing the window ends the app and the backend tree", gone !== null);
  for (const pid of treePids) if (alive(pid)) killTree(pid);
}
console.log(`\n${results.filter(Boolean).length}/${results.length} checks passed`);
process.exit(results.every(Boolean) ? 0 : 1);
