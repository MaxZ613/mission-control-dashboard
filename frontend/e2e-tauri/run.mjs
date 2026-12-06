// End-to-end check of the Tauri sidecar against the real debug app (brief S Â§5). Not part of `pnpm verify`.
//
//   pnpm tauri build --debug --no-bundle     (this script does not build; `tauri dev` overwrites that exe with a dev-server one,
//                                             so rebuild after dev.mjs)
//   node e2e-tauri/run.mjs                   (or: pnpm tauri:check)
//
// It launches src-tauri/target/debug/mission-control.exe with DASHBOARD_BACKEND=demo and WebView2 remote debugging,
// drives the page over the DevTools protocol, and checks every exit path by PID. It never kills by image name:
// only `taskkill /PID` (with /T for the backend tree or the app's own cleanup).
import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import {
  alive,
  backendTree,
  closeMainWindow,
  connectCdp,
  exe,
  freePort,
  frontendDir,
  killOnly,
  killTree,
  pidsWithWindows,
  sleep,
  suspendPids,
  until,
  windowMinimized,
  windowInsets,
  webviewProfile,
} from "./lib.mjs";
if (!existsSync(exe)) {
  console.error(`missing ${exe}: run "pnpm tauri build --debug --no-bundle" first`);
  process.exit(2);
}

const unit = spawnSync(process.execPath, ["--test", path.join(frontendDir, "e2e-tauri", "tree.test.mjs")], {
  stdio: "inherit",
});
if (unit.status !== 0) {
  console.error("the process-tree unit tests failed: not touching any process");
  process.exit(1);
}

const results = [];
function record(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
}

async function launch(extraEnv = {}) {
  const debugPort = await freePort();
  const env = {
    ...process.env,
    DASHBOARD_BACKEND: "demo",
    DASHBOARD_MULTI_INSTANCE: "1", // the single-instance lock is per app identifier; scenario 6 turns it back on
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}`,
    WEBVIEW2_USER_DATA_FOLDER: webviewProfile(),
    ...extraEnv,
  };
  delete env.DASHBOARD_DEV_ORIGINS; // the app decides this itself
  const child = spawn(exe, [], { env, stdio: "ignore", windowsHide: false });
  const app = { pid: child.pid, debugPort, cdp: null, exited: false };
  child.on("exit", () => {
    app.exited = true;
  });
  app.cdp = await connectCdp(debugPort, "tauri.localhost");
  return app;
}

async function cleanup(app) {
  app.cdp?.close();
  if (alive(app.pid)) killTree(app.pid);
}

const healthFetch = (base) =>
  `(async () => { const r = await fetch(${JSON.stringify(base)} + "/api/health"); return { status: r.status, body: await r.json() }; })()`;

// ---- scenarios --------------------------------------------------------------------------------------------------

async function scenarioNormal() {
  console.log("\n# Scenario 1: normal life, restart, window close");
  const app = await launch();
  try {
    const cdp = app.cdp;
    record(
      "page origin is http://tauri.localhost",
      (await cdp.evaluate("location.origin")) === "http://tauri.localhost",
    );

    const base1 = await cdp.invoke("get_api_base");
    record(
      "get_api_base resolves to a loopback URL",
      /^http:\/\/127\.0\.0\.1:\d+$/.test(base1.ok ?? ""),
      base1.ok ?? base1.err,
    );

    const health1 = await cdp.evaluate(healthFetch(base1.ok)).catch((e) => ({ error: String(e) }));
    record(
      "fetch /api/health from the real webview origin: 200 (CORS + Origin guard, G3)",
      health1.status === 200,
      JSON.stringify(health1).slice(0, 80),
    );

    await sleep(500);
    const csp = cdp.consoleLines.filter((l) => /content security policy|refused to/i.test(l));
    record("no CSP violation for invoke or fetch (R1)", csp.length === 0, csp.join(" | "));

    const status1 = await cdp.invoke("backend_status");
    record("backend_status is running", status1.ok === "running", String(status1.ok ?? status1.err));

    const tree1 = backendTree(app.pid);
    record(
      "the backend runs as a child process tree",
      tree1.pids.length >= 1,
      `pids ${tree1.pids.join(",")}`,
    );
    // CREATE_NO_WINDOW still gives a console process an (invisible) conhost, so the check is: no window at all.
    const windows = pidsWithWindows(tree1.pids);
    record(
      "no visible window in the backend tree (CREATE_NO_WINDOW)",
      windows.length === 0,
      `${tree1.names.join(",")}; windows: ${windows.join(",") || "none"}`,
    );

    // Listen first, then kill the backend's tree from outside.
    await cdp.evaluate(`(async () => {
      window.__exited = null;
      const handler = window.__TAURI_INTERNALS__.transformCallback((e) => { window.__exited = e.payload; });
      await window.__TAURI_INTERNALS__.invoke("plugin:event|listen", { event: "backend-exited", target: { kind: "Any" }, handler });
      return true;
    })()`);
    for (const root of tree1.rootPids) killTree(root);
    const payload = await until(async () => cdp.evaluate("window.__exited"), 8_000, 100);
    record(
      "killing the backend emits backend-exited { code }",
      payload !== null && "code" in payload,
      JSON.stringify(payload),
    );
    const status2 = await until(
      async () => ((await cdp.invoke("backend_status")).ok === "exited" ? "exited" : null),
      3_000,
    );
    record("backend_status is exited afterwards", status2 === "exited");
    const base2 = await cdp.invoke("get_api_base");
    record(
      "get_api_base rejects once the backend is gone",
      base2.err !== undefined,
      String(base2.err ?? base2.ok),
    );

    await cdp.evaluate("window.__exited = null; true");
    const restarted = await cdp.invoke("restart_backend");
    record(
      "restart_backend resolves to a new URL",
      /^http:\/\/127\.0\.0\.1:\d+$/.test(restarted.ok ?? "") && restarted.ok !== base1.ok,
      restarted.ok ?? restarted.err,
    );
    const health2 = await cdp.evaluate(healthFetch(restarted.ok)).catch((e) => ({ error: String(e) }));
    record("health is 200 on the new URL", health2.status === 200);
    record("a restart is not reported as backend-exited", (await cdp.evaluate("window.__exited")) === null);
    record(
      "backend_status is running after the restart",
      (await cdp.invoke("backend_status")).ok === "running",
    );

    // B5: the webview may call open_desktop_session (the capability allows it), and a malformed or planted id is
    // refused in Rust before the registry or the opener is reached. Only bad ids here: nothing is ever opened.
    const refused = await cdp.evaluate(`Promise.all(${JSON.stringify([
      "local_x",
      "https://example.com/",
      "claude://claude.ai/epitaxy/local_0a1b2c3d-0000-4000-8000-00000000abcd",
      "local_../../../../../../../../../../../../",
      `local_${"a".repeat(5000)}`,
    ])}.map((desktopId) => window.__TAURI_INTERNALS__.invoke("open_desktop_session", { desktopId })
      .catch((e) => "error: " + String(e))))`);
    record(
      "open_desktop_session is allowed and refuses every malformed id (B5)",
      Array.isArray(refused) && refused.every((r) => r === "invalid"),
      JSON.stringify(refused),
    );

    // B6a fix round (review HIGH): the real app signs the run-detail route (signing.rs SIGNABLE) and the demo backend
    // answers it with a verified 200. The id comes from a signed /live answer, as the page gets it.
    const detail = await cdp.evaluate(`(async () => {
      const T = window.__TAURI_INTERNALS__;
      const EMPTY = "e3b0c44298fc1c149afbf4c8" + "996fb92427ae41e4649b" + "934ca495991b7852b855";
      const hex = async (text) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)))]
        .map((b) => b.toString(16).padStart(2, "0")).join("");
      const get = async (path) => {
        const header = await T.invoke("sign_request", { method: "GET", path, bodySha256Hex: EMPTY });
        const r = await fetch(${JSON.stringify(restarted.ok)} + path, { headers: { "X-MC-Auth": header } });
        const text = await r.text();
        const proof = r.headers.get("X-MC-Auth-Response") ?? "";
        const verified = await T.invoke("verify_response", { nonce: header.split(".")[2], status: r.status,
          bodySha256Hex: await hex(text), proof });
        return { status: r.status, verified, body: verified ? JSON.parse(text) : null };
      };
      try {
        const live = await get("/api/agents/live?privacy=off");
        const id = live.body?.groups?.[0]?.root_run_id;
        if (typeof id !== "string") return { error: "no run in /live", status: live.status };
        const run = await get("/api/agents/run?id=" + id + "&privacy=off");
        return { status: run.status, verified: run.verified, same: run.body?.run?.run_id === id };
      } catch (e) { return { error: String(e) }; }
    })()`);
    record(
      "the real app signs /api/agents/run and gets a verified detail (B6a)",
      detail?.status === 200 && detail.verified === true && detail.same === true,
      JSON.stringify(detail),
    );

    const tree2 = backendTree(app.pid);
    record(
      "the restarted backend has its own process tree",
      tree2.pids.length >= 1 && !tree2.pids.some((p) => tree1.pids.includes(p) && alive(p)),
    );

    cdp.close();
    const closedAt = Date.now();
    closeMainWindow(app.pid);
    const gone = await until(() => !alive(app.pid), 8_000, 50);
    const took = ((Date.now() - closedAt) / 1000).toFixed(1);
    record(
      "closing the window exits the app within 5 s",
      gone !== null && Date.now() - closedAt <= 5_000,
      `${took} s`,
    );
    const left = tree2.pids.filter(alive);
    record("no backend process is left after the window close", left.length === 0, left.join(","));
  } finally {
    await cleanup(app);
  }
}

async function scenarioAppKilled() {
  console.log("\n# Scenario 2: the app is killed (TerminateProcess by PID)");
  const app = await launch();
  try {
    const base = await app.cdp.invoke("get_api_base");
    record("backend is up before the kill", /^http:/.test(base.ok ?? ""));
    const tree = backendTree(app.pid);
    suspendPids(tree.pids); // frozen backends cannot see stdin EOF, so only the job object can end them
    app.cdp.close();
    killOnly(app.pid); // no /T: only the app dies, the job object has to take the backend with it
    const killedAt = Date.now();
    const gone = await until(() => tree.pids.every((p) => !alive(p)), 2_000, 50);
    record(
      "the backend tree is gone within 2 s of the app being killed (job object)",
      gone !== null,
      `${((Date.now() - killedAt) / 1000).toFixed(1)} s, pids ${tree.pids.join(",")}`,
    );
  } finally {
    await cleanup(app);
  }
}

async function scenarioNoPython() {
  console.log("\n# Scenario 3: DASHBOARD_PYTHON points at nothing");
  const missing = path.join(frontendDir, "e2e-tauri", "no-such-python.exe");
  const app = await launch({ DASHBOARD_PYTHON: missing });
  try {
    const r = await app.cdp.invoke("get_api_base");
    record(
      "get_api_base rejects with the python-not-found reason",
      (r.err ?? "").includes("python not found"),
      r.err ?? String(r.ok),
    );
    record("the reason names the expected path", (r.err ?? "").includes("no-such-python.exe"));
    record("backend_status is exited", (await app.cdp.invoke("backend_status")).ok === "exited");
    // Without a native caption the window needs its own buttons even when the app has no backend to show.
    const closeButton = await until(
      () => app.cdp.evaluate(`document.querySelector('button[aria-label="Close"]') !== null`),
      10_000,
    );
    record("the title bar's Close button is there while the backend failed", Boolean(closeButton));
    app.cdp.close();
    closeMainWindow(app.pid);
    const gone = await until(() => !alive(app.pid), 8_000, 50);
    record("the app still closes normally without a backend", gone !== null);
  } finally {
    await cleanup(app);
  }
}

async function scenarioRestartFromRunning() {
  console.log("\n# Scenario 4: restart from running, and concurrent restarts (single flight)");
  const app = await launch();
  try {
    const cdp = app.cdp;
    const base = await cdp.invoke("get_api_base");
    const oldTree = backendTree(app.pid);
    await cdp.evaluate(`(async () => {
      window.__exited = null;
      const handler = window.__TAURI_INTERNALS__.transformCallback((e) => { window.__exited = e.payload; });
      await window.__TAURI_INTERNALS__.invoke("plugin:event|listen", { event: "backend-exited", target: { kind: "Any" }, handler });
      return true;
    })()`);
    const restarted = await cdp.invoke("restart_backend");
    record(
      "restart from running resolves to a new URL",
      /^http:/.test(restarted.ok ?? "") && restarted.ok !== base.ok,
      restarted.ok ?? restarted.err,
    );
    await sleep(3_000);
    record(
      "no backend-exited within 3 s of a restart from running",
      (await cdp.evaluate("window.__exited")) === null,
    );
    record(
      "the old backend tree is gone after the restart",
      oldTree.pids.every((p) => !alive(p)),
    );

    // Two restarts and a get_api_base at once: one new backend, and all three answers are the same live URL.
    const before = backendTree(app.pid);
    const answers = await cdp.evaluate(`Promise.all([
      window.__TAURI_INTERNALS__.invoke("restart_backend"),
      window.__TAURI_INTERNALS__.invoke("restart_backend"),
      window.__TAURI_INTERNALS__.invoke("get_api_base"),
    ].map((p) => p.then((ok) => ({ ok }), (e) => ({ err: String(e) }))))`);
    const urls = answers.map((a) => a.ok);
    record(
      "concurrent restarts and get_api_base resolve to the same URL",
      urls.every((u) => u === urls[0] && /^http:/.test(u ?? "")),
      JSON.stringify(urls),
    );
    const health = await cdp.evaluate(healthFetch(urls[0])).catch((e) => ({ error: String(e) }));
    record("that URL is live (health 200)", health.status === 200);
    await sleep(1_000);
    record(
      "no backend-exited after the concurrent restarts",
      (await cdp.evaluate("window.__exited")) === null,
    );
    const after = backendTree(app.pid);
    record(
      "exactly one new backend root exists (single flight)",
      after.rootPids.length === 1 && !before.rootPids.includes(after.rootPids[0]),
      `roots ${after.rootPids.join(",")}`,
    );
  } finally {
    await cleanup(app);
  }
}

async function scenarioBackendIgnoresEof() {
  console.log("\n# Scenario 5: a backend that ignores stdin EOF, then the window closes");
  const app = await launch();
  try {
    const base = await app.cdp.invoke("get_api_base");
    record("backend is up", /^http:/.test(base.ok ?? ""));
    const tree = backendTree(app.pid);
    record("the filtered tree is not empty", tree.pids.length >= 1, tree.pids.join(","));
    suspendPids(tree.pids); // only PIDs from the creation-time-filtered tree
    app.cdp.close();
    closeMainWindow(app.pid); // returns once the close is posted (PowerShell start-up is not counted)
    const closedAt = Date.now();
    const gone = await until(() => !alive(app.pid) && tree.pids.every((p) => !alive(p)), 9_000, 50);
    const took = (Date.now() - closedAt) / 1000;
    record(
      "app and frozen backend tree are gone within 7 s (4 s grace + reaping)",
      gone !== null && took <= 7,
      `${took.toFixed(1)} s`,
    );
  } finally {
    await cleanup(app);
  }
}

async function scenarioSingleInstance() {
  console.log("\n# Scenario 6: a second launch focuses the first window and exits (single instance)");
  // The lock is per app identifier: another Mission Control (yours, or another session's) would make the "first" app below the second one.
  const others = spawnSync("tasklist", ["/FI", "IMAGENAME eq mission-control.exe", "/NH", "/FO", "CSV"], {
    encoding: "utf8",
  }).stdout;
  if (others.includes("mission-control.exe")) {
    console.log(
      "SKIP  another Mission Control is running and holds the single-instance lock; close it and re-run",
    );
    record("single-instance scenario skipped: another Mission Control holds the lock", false);
    return;
  }
  const app = await launch({ DASHBOARD_MULTI_INSTANCE: "0" });
  let second = null;
  try {
    const base = await app.cdp.invoke("get_api_base");
    record("the first app is up", /^http:/.test(base.ok ?? ""));
    const before = backendTree(app.pid);
    record("exactly one backend tree", before.rootPids.length === 1, before.rootPids.join(","));
    record("the first window is minimized for the test", windowMinimized(app.pid, true));

    const child = spawn(exe, [], {
      env: { ...process.env, DASHBOARD_BACKEND: "demo", DASHBOARD_MULTI_INSTANCE: "0" },
      stdio: "ignore",
    });
    second = { pid: child.pid, exited: false };
    child.on("exit", () => {
      second.exited = true;
    });
    const t0 = Date.now();
    let secondBackends = 0; // sampled while the second process is alive (its PID could be reused afterwards)
    const gone = await until(
      () => {
        if (second.exited) return true;
        secondBackends = Math.max(secondBackends, backendTree(second.pid).pids.length);
        return false;
      },
      10_000,
      100,
    );
    record(
      "the second process exits within a few seconds",
      gone !== null,
      `${((Date.now() - t0) / 1000).toFixed(1)} s`,
    );
    await sleep(1500);
    record("the second launch started no backend", secondBackends === 0, String(secondBackends));
    const after = backendTree(app.pid);
    record(
      "the first app still has exactly its one backend tree",
      after.rootPids.length === 1 && after.rootPids[0] === before.rootPids[0],
      after.rootPids.join(","),
    );
    record(
      "the first app is still alive and answers",
      alive(app.pid) && (await app.cdp.evaluate("1 + 1")) === 2,
    );
    record("the first window was restored from minimized and shown", !windowMinimized(app.pid));
  } finally {
    if (second !== null && !second.exited && alive(second.pid)) killTree(second.pid);
    await cleanup(app);
  }
}

async function scenarioTitleBar() {
  console.log(
    "\n# Scenario 7: the custom title bar (no native caption), maximise, fullscreen and its Close button",
  );
  const app = await launch();
  try {
    const cdp = app.cdp;
    const base = await cdp.invoke("get_api_base");
    record("the app is up", /^http:/.test(base.ok ?? ""));
    const q = (name) => `document.querySelector('button[aria-label="${name}"]')`;
    const has = (name) => cdp.evaluate(`${q(name)} !== null`);
    const drawn = await until(() => has("Close"), 10_000);
    record(
      "the page draws its own Minimize, Maximize and Close buttons",
      Boolean(drawn) && (await has("Minimize")) && (await has("Maximize")),
    );
    record(
      "the bar is a drag region",
      await cdp.evaluate(`document.querySelector("header[data-tauri-drag-region]") !== null`),
    );

    // The window may start maximised (the window-state plugin remembers it): begin from the restored size.
    if (await has("Restore")) {
      await cdp.evaluate(`${q("Restore")}.click(); true`);
      await until(() => has("Maximize"), 5_000);
    }
    const insets = windowInsets(app.pid);
    record(
      "the window has no native caption (the client area starts at the window's top edge, within the 1px border)",
      insets !== null && insets.top <= 2,
      insets === null ? "no window" : `top ${insets.top}px, left ${insets.left}px`,
    );
    // Maximise: the button flips to Restore (capabilities: toggle-maximize, is-maximized) and back.
    await cdp.evaluate(`${q("Maximize")}.click(); true`);
    record("Maximize turns the button into Restore", Boolean(await until(() => has("Restore"), 5_000)));
    await cdp.evaluate(`${q("Restore")}.click(); true`);
    record("Restore turns it back into Maximize", Boolean(await until(() => has("Maximize"), 5_000)));

    // F11: fullscreen hides the bar (capability: set-fullscreen), F11 again brings it back.
    const f11 = `window.dispatchEvent(new KeyboardEvent("keydown", { key: "F11", bubbles: true, cancelable: true })); true`;
    await cdp.evaluate(f11);
    record(
      "F11 enters fullscreen and the title bar hides",
      Boolean(await until(async () => !(await has("Close")), 5_000)),
    );
    await cdp.evaluate(
      `window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true`,
    );
    record(
      "Escape leaves fullscreen and the title bar returns",
      Boolean(await until(() => has("Close"), 5_000)),
    );

    const tree = backendTree(app.pid);
    const closedAt = Date.now();
    await cdp.evaluate(`${q("Close")}.click(); true`).catch(() => undefined);
    const gone = await until(() => !alive(app.pid), 8_000, 50);
    record(
      "the Close button exits the app within 5 s",
      gone !== null && Date.now() - closedAt <= 5_000,
      `${((Date.now() - closedAt) / 1000).toFixed(1)} s`,
    );
    const left = tree.pids.filter(alive);
    record("no backend process is left after the Close button", left.length === 0, left.join(","));
  } finally {
    await cleanup(app);
  }
}

/** The main window's rectangle on the screen (`left top width height`), or null when it has none (`GetWindowRect`). */
function windowRect(pid) {
  const script = `Add-Type -Namespace W -Name R -MemberDefinition '[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, int[] r);'; $p = Get-Process -Id ${pid} -ErrorAction SilentlyContinue; if ($p -and $p.MainWindowHandle -ne 0) { $r = New-Object int[] 4; [void][W.R]::GetWindowRect($p.MainWindowHandle, $r); "$($r[0]) $($r[1]) $($r[2]) $($r[3])" }`;
  const out = spawnSync("powershell", ["-NoProfile", "-Command", script], { encoding: "utf8" }).stdout.trim();
  return out === "" ? null : out.split(" ").map(Number);
}

async function scenarioEditDrag() {
  console.log("\n# Scenario 8: dragging a card in edit mode does not move the window (stage 2, G2)");
  const app = await launch();
  try {
    const cdp = app.cdp;
    const base = await cdp.invoke("get_api_base");
    record("the app is up", /^http:/.test(base.ok ?? ""));
    const q = (name) => `document.querySelector('button[aria-label="${name}"]')`;
    await until(() => cdp.evaluate(`${q("Close")} !== null`), 10_000);
    if (await cdp.evaluate(`${q("Restore")} !== null`)) {
      // A maximised window cannot show the "does not move" check: begin from the restored size.
      await cdp.evaluate(`${q("Restore")}.click(); true`);
      await until(() => cdp.evaluate(`${q("Maximize")} !== null`), 5_000);
    }
    const wide = await until(
      async () => ((await cdp.evaluate("window.innerWidth")) > 1100 ? true : null),
      5_000,
    );
    record(
      "the window is wide enough to edit (above 1100 px)",
      wide === true,
      `${await cdp.evaluate("window.innerWidth")} px`,
    );

    const clickByText = (label) =>
      cdp.evaluate(
        `(() => { const b = [...document.querySelectorAll("button")].find((x) => x.textContent.trim() === ${JSON.stringify(label)}); if (!b) return false; b.click(); return true; })()`,
      );
    const grip = (title) => `document.querySelector('button[aria-label="Move ${title}"]')`;
    // The app can be "up" (the window chrome is there) before the grid and its Edit layout button have rendered, and the
    // button is disabled until the layout has loaded: click it until the grips appear (G6: a cold first run clicked too early).
    record(
      "Edit layout starts edit mode",
      Boolean(
        await until(async () => {
          if (await cdp.evaluate(`${grip("System")} !== null`)) return true;
          await clickByText("Edit layout");
          return null;
        }, 15_000),
      ),
    );

    const cardTop = (widget) =>
      cdp.evaluate(
        `(() => { const c = document.querySelector('[data-widget="${widget}"]'); const r = c.getBoundingClientRect(); return { x: r.left, y: r.top }; })()`,
      );
    const before = await cardTop("weather");
    const rectBefore = windowRect(app.pid);
    const g = await cdp.evaluate(
      `(() => { const r = ${grip("Weather")}.getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()`,
    );
    const target = await cardTop("system");
    const mouse = (type, x, y) =>
      cdp.send("Input.dispatchMouseEvent", {
        type,
        x,
        y,
        button: "left",
        buttons: type === "mouseReleased" ? 0 : 1,
        clickCount: 1,
      });
    await mouse("mouseMoved", g.x, g.y);
    await mouse("mousePressed", g.x, g.y);
    for (let i = 1; i <= 20; i += 1)
      await mouse(
        "mouseMoved",
        g.x + ((target.x + 60 - g.x) * i) / 20,
        g.y + ((target.y + 40 - g.y) * i) / 20,
      );
    await sleep(300);
    record(
      "the placeholder shows while the card is dragged",
      await cdp.evaluate(`document.querySelector(".react-grid-placeholder") !== null`),
    );
    await mouse("mouseReleased", target.x + 60, target.y + 40);
    await sleep(500);
    const after = await cardTop("weather");
    record(
      "the grid's drag moved the card",
      Math.abs(after.x - before.x) > 40 || Math.abs(after.y - before.y) > 40,
      `from ${Math.round(before.x)},${Math.round(before.y)} to ${Math.round(after.x)},${Math.round(after.y)}`,
    );
    const rectAfter = windowRect(app.pid);
    record(
      "the window did not move or resize",
      rectBefore !== null && rectAfter !== null && rectBefore.every((v, i) => v === rectAfter[i]),
      `${rectBefore?.join(",")} -> ${rectAfter?.join(",")}`,
    );
    record(
      "Cancel leaves edit mode (after the confirmation)",
      (await clickByText("Cancel")) === true &&
        (await clickByText("Discard changes")) === true &&
        Boolean(await until(() => cdp.evaluate(`${grip("System")} === null`), 5_000)),
    );
  } finally {
    await cleanup(app);
  }
}

for (const scenario of [
  scenarioNormal,
  scenarioAppKilled,
  scenarioNoPython,
  scenarioRestartFromRunning,
  scenarioBackendIgnoresEof,
  scenarioSingleInstance,
  scenarioTitleBar,
  scenarioEditDrag,
]) {
  try {
    await scenario();
  } catch (e) {
    record(`${scenario.name} ran to the end`, false, String(e));
  }
}

const failed = results.filter((r) => !r.ok);
console.log(`\n${results.length - failed.length}/${results.length} checks passed`);
process.exit(failed.length === 0 ? 0 : 1);
