// F5: a 10-minute soak of the RELEASE exe against the real backend (server.py). Not part of `pnpm verify`.
//
//   node e2e-tauri/soak.mjs <project-root> <out.txt> [minutes=10]
//
// <project-root> is the folder with server.py and the real data files. It prints and writes NUMBERS ONLY (hashes, sizes,
// times, megabytes, counts): no task names, no symbols, no raw JSON. DASHBOARD_V2_PRUNE and DASHBOARD_BACKEND are unset.
// Timeline: memory every 30 s; at 40% of the run the backend is restarted (restart_backend, then the banner's Restart,
// because the page still has the old URL); at 70% its process tree is killed from outside, the banner must appear and
// Restart recovers; at the end the window is closed normally and no process of the app's tree may be left. Kills only
// by PID.
import { createHash } from "node:crypto";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, readFileSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import {
  alive,
  closeMainWindow,
  connectCdp,
  freePort,
  frontendDir,
  killTree,
  sleep,
  until,
  webviewProfile,
} from "./lib.mjs";
import { backendTreeFrom, descendants, parseProcessJson } from "./tree.mjs";

const [root, outFile, minutesArg] = process.argv.slice(2);
const minutes = Number(minutesArg ?? 10);
const exe = path.join(frontendDir, "src-tauri", "target", "release", "mission-control.exe");
if (!root || !outFile || !existsSync(path.join(root, "server.py"))) {
  console.error("usage: node e2e-tauri/soak.mjs <project-root with server.py> <out.txt> [minutes]");
  process.exit(2);
}
if (!existsSync(exe)) {
  console.error(`missing ${exe}: run "pnpm tauri build --no-bundle" first`);
  process.exit(2);
}

const lines = [];
const say = (text) => {
  lines.push(text);
  console.log(text);
};

// ---- the real data files: hash, size, mtime; never the contents -------------------------------------------------
// Stage 2 adds the two files the backend may write for the user: the soak edits neither, so each must be absent both
// before and after, or identical (an absent file that appeared would show as a change).
const FILES = ["deadlines.txt", "deadlines_archive.txt", "dashboard-layouts.json", "dashboard-settings.json"];
function fingerprint() {
  return FILES.map((name) => {
    const file = path.join(root, name);
    if (!existsSync(file)) return { name, exists: false };
    const st = statSync(file);
    return {
      name,
      exists: true,
      sha256: createHash("sha256").update(readFileSync(file)).digest("hex"),
      size: st.size,
      mtimeMs: st.mtimeMs,
    };
  });
}
const describeFile = (f) =>
  f.exists ? `sha256 ${f.sha256} size ${f.size} mtime ${new Date(f.mtimeMs).toISOString()}` : "absent";

// ---- processes, by PID ------------------------------------------------------------------------------------------
function table() {
  const out = spawnSync(
    "powershell",
    [
      "-NoProfile",
      "-Command",
      "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine,WorkingSetSize,@{n='Created';e={ if ($_.CreationDate) { ([DateTimeOffset]$_.CreationDate).ToUnixTimeMilliseconds() } else { $null } }} | ConvertTo-Json -Compress",
    ],
    { encoding: "utf8", maxBuffer: 64 * 1024 * 1024 },
  );
  return parseProcessJson(out.stdout);
}
const REAL = /(^|[\\/ "])server\.py/;
const mb = (bytes) => Math.round((bytes / 1024 / 1024) * 10) / 10;

/** Working sets in MB of the app, its webview processes and its backend tree, plus their PIDs. */
/** PID to creation time, as first seen: a leftover counts as ours only if it still has that very creation time. */
const createdSeen = new Map();
function sample(appPid) {
  const t = table();
  const app = t.find((p) => p.ProcessId === appPid);
  if (!app) return null;
  const all = descendants(t, app);
  for (const [pid, row] of all) createdSeen.set(pid, row.Created);
  const tree = backendTreeFrom(t, appPid, REAL);
  const backend = new Set(tree.pids);
  let webview = 0;
  let back = 0;
  for (const [pid, row] of all) {
    if (pid === appPid) continue;
    if (backend.has(pid)) back += row.WorkingSetSize ?? 0;
    else webview += row.WorkingSetSize ?? 0;
  }
  return {
    appMb: mb(app.WorkingSetSize ?? 0),
    webviewMb: mb(webview),
    backendMb: mb(back),
    pids: [...all.keys()],
    backendRoots: tree.rootPids,
    processCount: all.size,
  };
}

const bannerText = (cdp) =>
  cdp.evaluate(`[...document.querySelectorAll('[role=alert]')].map((e) => e.textContent).join(' | ')`);
const pillText = (cdp) =>
  cdp.evaluate(`(document.querySelector('[role=status][aria-label=Connection]') ?? {}).textContent ?? ''`);
const clickRestart = (cdp) =>
  cdp.evaluate(
    `(() => { const b = [...document.querySelectorAll('[role=alert] button')].find((x) => /restart/i.test(x.textContent)); if (!b) return false; b.click(); return true; })()`,
  );
/** The age text of the System panel ("3 s ago") as a number of seconds, or null. */
const systemAge = (cdp) =>
  cdp.evaluate(
    `(() => { const r = [...document.querySelectorAll('section')].find((s) => s.querySelector('h2')?.textContent === 'System'); const m = /(\\d+) s ago/.exec(r?.textContent ?? ''); return m ? Number(m[1]) : null; })()`,
  );

/**
 * The soak watches the Overview. If something other than this script (a stray click on the visible window) moved the
 * page to Settings or another layout, click "Overview" again and count it, so the numbers file says how often it happened.
 */
let viewResets = 0;
const ensureOverview = async (cdp) => {
  const moved = await cdp
    .evaluate(
      `(() => { if (document.querySelector('h1')?.textContent === 'Overview') return false; const b = [...document.querySelectorAll('nav[aria-label=Main] button')].find((x) => x.textContent.trim() === 'Overview'); if (!b) return false; b.click(); return true; })()`,
    )
    .catch(() => false);
  if (moved) viewResets += 1;
  return moved;
};

// ---- the run ----------------------------------------------------------------------------------------------------
const before = fingerprint();
say(`soak of the release exe, ${minutes} min, real backend (server.py), DASHBOARD_V2_PRUNE unset`);
for (const f of before) say(`before ${f.name}: ${describeFile(f)}`);

const debugPort = await freePort();
const env = {
  ...process.env,
  DASHBOARD_ROOT: root,
  DASHBOARD_MULTI_INSTANCE: "1",
  WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}`,
  WEBVIEW2_USER_DATA_FOLDER: webviewProfile(),
};
for (const name of ["DASHBOARD_V2_PRUNE", "DASHBOARD_BACKEND", "DASHBOARD_DEV_ORIGINS", "DASHBOARD_PYTHON"])
  delete env[name];
const child = spawn(exe, [], { env, stdio: "ignore" });
const appPid = child.pid;
/** Set when the app process ends on its own: { code, signal, at } (seconds into the run). */
let exited = null;
child.on("exit", (code, signal) => {
  exited = { code, signal, at: Math.round((Date.now() - startedAt) / 1000) };
  say(`!! the app process ended: code ${code}, signal ${signal}, ${exited.at} s into the run`);
});
const everPids = new Set([appPid]);
const checks = [];
const check = (name, ok, detail = "") => {
  checks.push(ok);
  say(`${ok ? "PASS" : "FAIL"} ${name}${detail ? ` (${detail})` : ""}`);
};
const peak = { webviewMb: 0, backendMb: 0, appMb: 0 };
const memory = [];
let startedAt = Date.now();
let cdp = null;

/** Waits for the banner to go and the pill to read live again. */
const recovered = (c) =>
  until(
    async () => {
      await ensureOverview(c);
      return (await bannerText(c)) === "" && (await pillText(c)).includes("All sources live");
    },
    60_000,
    500,
  );

try {
  cdp = await connectCdp(debugPort, "tauri.localhost");
  // A page that is gone must fail a call, not hang it: every evaluate gives up after 15 s.
  const evaluate = cdp.evaluate.bind(cdp);
  cdp.evaluate = (expression) =>
    Promise.race([
      evaluate(expression),
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error("the page did not answer in 15 s")), 15_000),
      ),
    ]);
  const live = await until(async () => (await pillText(cdp)).includes("All sources live"), 90_000, 1000);
  check("the pill reads 'All sources live' after start", live !== null, `pill: ${await pillText(cdp)}`);
  startedAt = Date.now();
  const elapsed = () => (Date.now() - startedAt) / 1000;

  let restartDone = false;
  let killDone = false;
  let nextMemory = 0;
  let tick = 0;
  const cpuReadings = [];
  while (elapsed() < minutes * 60) {
    if (exited !== null) break;
    await ensureOverview(cdp);
    if (++tick % 5 === 0) {
      // The CPU ring's label ("CPU 23 percent"): the backend's CPU reading as the page shows it.
      const label = await cdp
        .evaluate(
          `document.querySelector('[role=img][aria-label^="CPU "]')?.getAttribute('aria-label') ?? ''`,
        )
        .catch(() => "");
      const cpu = Number(/CPU (\d+) percent/.exec(label)?.[1] ?? Number.NaN);
      if (Number.isFinite(cpu)) cpuReadings.push(cpu);
    }
    if (elapsed() >= nextMemory) {
      const s = sample(appPid);
      if (s === null) say(`t=${Math.round(elapsed())}s the app is not in the process table`);
      if (s) {
        s.pids.forEach((p) => everPids.add(p));
        memory.push({ t: Math.round(elapsed()), ...s });
        for (const k of Object.keys(peak)) peak[k] = Math.max(peak[k], s[k]);
        if (process.env.SOAK_DIAG === "1" && !(await pillText(cdp)).includes("All sources live")) {
          // Diagnostics (console only, never in the numbers file): what is the page showing?
          const page = await cdp
            .evaluate(
              `JSON.stringify({ href: location.href, h1: document.querySelector('h1')?.textContent ?? null, vis: document.visibilityState, alerts: [...document.querySelectorAll('[role=alert]')].length, bodyLen: document.body.innerText.length, pill: document.querySelector('[role=status]')?.textContent ?? null })`,
            )
            .catch((e) => `evaluate failed: ${String(e).slice(0, 80)}`);
          console.log(
            `   diag: ${page}; console errors so far ${cdp.consoleLines.filter((l) => /^(error|exception)/.test(l)).length}`,
          );
          for (const l of cdp.consoleLines.slice(-4)) console.log(`   diag console: ${l.slice(0, 110)}`);
        }
        say(
          `t=${String(Math.round(elapsed())).padStart(3)}s webview ${s.webviewMb} MB, backend ${s.backendMb} MB, app ${s.appMb} MB, processes ${s.processCount}, pill "${await pillText(cdp)}", system age ${await systemAge(cdp)} s`,
        );
      }
      nextMemory += 30;
    }
    if (!restartDone && elapsed() >= minutes * 60 * 0.4) {
      restartDone = true;
      say(`-- minute ${(elapsed() / 60).toFixed(1)}: restart`);
      const oldRoots = sample(appPid)?.backendRoots ?? [];
      const r = await cdp.invoke("restart_backend");
      check(
        "restart_backend resolves to a new URL",
        /^http:\/\/127\.0\.0\.1:\d+$/.test(r.ok ?? ""),
        r.ok ? "url" : (r.err ?? "").slice(0, 80),
      );
      // The page still points at the old URL, so its banner appears and its Restart button moves it to the new one.
      const banner = await until(
        async () => (await bannerText(cdp)).includes("Backend unreachable"),
        40_000,
        500,
      );
      check("after the command restart the banner appears (the page still has the old URL)", banner !== null);
      const clicked = await until(() => clickRestart(cdp), 5_000, 250);
      check("the banner's Restart button is there and was clicked", clicked !== null);
      const back = await recovered(cdp);
      check(
        "after the UI Restart the banner is gone and the pill is 'All sources live'",
        back !== null,
        `pill: ${await pillText(cdp)}`,
      );
      await ensureOverview(cdp);
      const a = await systemAge(cdp);
      await sleep(4000);
      const b = await systemAge(cdp);
      check(
        "values update after the restart (the System age keeps resetting)",
        a !== null && b !== null && b <= 5,
        `ages ${a} s, ${b} s`,
      );
      check(
        "the old backend tree is gone",
        oldRoots.every((p) => !alive(p)),
      );
    }
    if (!killDone && elapsed() >= minutes * 60 * 0.7) {
      killDone = true;
      say(`-- minute ${(elapsed() / 60).toFixed(1)}: kill the backend tree from outside`);
      const roots = sample(appPid)?.backendRoots ?? [];
      check("found the backend root PID(s) to kill", roots.length >= 1, `${roots.length}`);
      for (const pid of roots) killTree(pid);
      const banner = await until(
        async () => (await bannerText(cdp)).includes("Backend unreachable"),
        40_000,
        500,
      );
      check("the banner appears after the backend was killed", banner !== null);
      const clicked = await until(() => clickRestart(cdp), 5_000, 250);
      check("Restart is offered and was clicked", clicked !== null);
      const back = await recovered(cdp);
      check(
        "Restart recovers: banner gone, pill 'All sources live'",
        back !== null,
        `pill: ${await pillText(cdp)}`,
      );
    }
    await sleep(1000);
  }
  const sorted = [...cpuReadings].sort((x, y) => x - y);
  const distinct = new Set(cpuReadings).size;
  say(
    `cpu_pct as shown, ${cpuReadings.length} readings: min ${sorted[0]}, median ${sorted[Math.floor(sorted.length / 2)]}, max ${sorted.at(-1)}, distinct values ${distinct}`,
  );
  check(
    "CPU readings look real: varied, not stuck at 0 or 100",
    cpuReadings.length >= 20 &&
      distinct >= 5 &&
      !cpuReadings.every((v) => v <= 1) &&
      !cpuReadings.every((v) => v >= 99),
  );
  say(`page moved off Overview by something other than the script: ${viewResets} time(s), each put back`);
  check(
    "the app stayed up for the whole run",
    exited === null,
    exited === null ? "" : `ended at ${exited.at} s, code ${exited.code}`,
  );
  const last = memory.at(-1);
  const first = memory[0];
  say(`webview MB: start ${first?.webviewMb}, end ${last?.webviewMb}, peak ${peak.webviewMb}`);
  say(`backend MB: start ${first?.backendMb}, end ${last?.backendMb}, peak ${peak.backendMb}`);
  say(`app MB: start ${first?.appMb}, end ${last?.appMb}, peak ${peak.appMb}`);
  const final = sample(appPid);
  if (final) final.pids.forEach((p) => everPids.add(p));
  cdp.close();
  cdp = null;
} catch (e) {
  check("the soak completed", false, String(e).slice(0, 200));
} finally {
  cdp?.close();
  // Close the window the way a user does (WM_CLOSE to the main window). It is retried once, and what the OS says about the
  // window is recorded, because a close that is not honoured within seconds is a finding, not a flake to hide.
  const windowInfo = () =>
    spawnSync(
      "powershell",
      [
        "-NoProfile",
        "-Command",
        `$p = Get-Process -Id ${appPid} -ErrorAction SilentlyContinue; if ($p) { "handle=$($p.MainWindowHandle -ne 0) responding=$($p.Responding)" } else { "gone" }`,
      ],
      { encoding: "utf8" },
    ).stdout.trim();
  say(`before close: ${windowInfo()}`);
  const closeTree = (() => {
    const t = table();
    const back = new Set(backendTreeFrom(t, appPid, REAL).pids);
    const app = t.find((p) => p.ProcessId === appPid);
    const all = app ? [...descendants(t, app).keys()] : [];
    return { back: [...back], web: all.filter((p) => p !== appPid && !back.has(p)) };
  })();
  const closedAt = Date.now();
  say(`close request: ${closeMainWindow(appPid) || "process gone"}`);
  // Where does the time go? When do the backend processes, the webview processes and the app itself end (seconds).
  const ends = {};
  void (async () => {
    while (ends.app === undefined && Date.now() - closedAt < 40_000) {
      const sec = Math.round((Date.now() - closedAt) / 100) / 10;
      if (ends.backend === undefined && closeTree.back.every((p) => !alive(p))) ends.backend = sec;
      if (ends.webview === undefined && closeTree.web.every((p) => !alive(p))) ends.webview = sec;
      if (!alive(appPid)) ends.app = sec;
      await sleep(250);
    }
  })();
  let gone = await until(() => !alive(appPid), 10_000, 200);
  if (gone === null) {
    say(`close not honoured after 10 s: ${windowInfo()}; closing again`);
    say(`second close request: ${closeMainWindow(appPid) || "process gone"}`);
    gone = await until(() => !alive(appPid), 20_000, 200);
  }
  await sleep(500);
  say(
    `seconds after the close request: backend tree gone ${ends.backend ?? "-"}, webview processes gone ${ends.webview ?? "-"}, app gone ${ends.app ?? "-"}`,
  );
  check("closing the window normally ends the app", gone !== null);
  await sleep(2000);
  // A PID can be reused later by an unrelated process: a leftover counts only if it still looks like ours.
  const now = table();
  const left = [...everPids].filter((p) => alive(p));
  const ours = left.filter((p) => {
    const row = now.find((r) => r.ProcessId === p);
    return (
      row !== undefined &&
      typeof row.Created === "number" &&
      row.Created === createdSeen.get(p) &&
      /server\.py|mission-control|msedgewebview2/i.test(`${row.Name} ${row.CommandLine ?? ""}`)
    );
  });
  check(
    "no process of the app's tree is left (by PID)",
    ours.length === 0,
    `pids seen ${everPids.size}, alive ${left.length}, ours ${ours.length}`,
  );
  for (const p of ours) killTree(p);
}

const after = fingerprint();
for (const f of after) say(`after  ${f.name}: ${describeFile(f)}`);
const same = before.every((b, i) => JSON.stringify(b) === JSON.stringify(after[i]));
check("every data and settings file is unchanged (hash, size, mtime; absent stays absent)", same);
say(`${checks.filter(Boolean).length}/${checks.length} checks passed`);
writeFileSync(outFile, lines.join("\n") + "\n", "utf8");
process.exit(checks.every(Boolean) ? 0 : 1);
