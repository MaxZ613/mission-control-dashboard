// Screenshots of the custom title bar in the real debug app (round-2 shell polish). Not part of any check.
//   pnpm tauri build --debug --no-bundle && node e2e-tauri/shots.mjs
import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import {
  alive,
  connectCdp,
  exe,
  freePort,
  frontendDir,
  killTree,
  sleep,
  until,
  webviewProfile,
} from "./lib.mjs";

const out = path.resolve(frontendDir, "..", "docs", "briefs", "fe1-p2a-shots");
mkdirSync(out, { recursive: true });

const debugPort = await freePort();
const env = {
  ...process.env,
  DASHBOARD_BACKEND: "demo",
  DASHBOARD_MULTI_INSTANCE: "1",
  WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: `--remote-debugging-port=${debugPort}`,
  WEBVIEW2_USER_DATA_FOLDER: webviewProfile(),
};
delete env.DASHBOARD_DEV_ORIGINS;
const child = spawn(exe, [], { env, stdio: "ignore" });
let cdp = null;
try {
  cdp = await connectCdp(debugPort, "tauri.localhost");
  const q = (name) => `document.querySelector('button[aria-label="${name}"]')`;
  const has = (name) => cdp.evaluate(`${q(name)} !== null`);
  await until(() => has("Close"), 15_000);
  await until(
    () => cdp.evaluate(`document.querySelector('[role="status"]')?.textContent?.includes("live") ?? false`),
    20_000,
  );
  const snap = async (name) => {
    await sleep(500);
    const { data } = await cdp.send("Page.captureScreenshot", { format: "png" });
    writeFileSync(path.join(out, `${name}.png`), Buffer.from(data, "base64"));
    console.log("saved", name);
  };
  // The window may start maximised (the window-state plugin remembers it): start every run from the restored size.
  if (await has("Restore")) {
    await cdp.evaluate(`${q("Restore")}.click(); true`);
    await until(() => has("Maximize"), 5_000);
  }
  await snap("titlebar-dark-restored");
  await cdp.evaluate(`${q("Switch to light theme")}.click(); true`);
  await snap("titlebar-light-restored");
  await cdp.evaluate(`${q("Maximize")}.click(); true`);
  await until(() => has("Restore"), 5_000);
  await snap("titlebar-light-maximized");
  await cdp.evaluate(`${q("Switch to dark theme")}.click(); true`);
  await snap("titlebar-dark-maximized");
  await cdp.evaluate(`${q("Restore")}.click(); true`);
  await until(() => has("Maximize"), 5_000);
  await cdp.evaluate(`${q("Close")}.click(); true`).catch(() => undefined);
  await until(() => !alive(child.pid), 10_000, 100);
} finally {
  cdp?.close();
  if (alive(child.pid)) killTree(child.pid);
}
