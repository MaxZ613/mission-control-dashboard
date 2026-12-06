// Shared by scripts/demo.mjs and playwright.config.ts: ports, the Python lookup and the environment wiring.
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const frontendDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
export const repoRoot = path.resolve(frontendDir, "..");

export function ports(env = process.env) {
  return { vitePort: Number(env.VITE_PORT ?? 5173), demoPort: Number(env.DEMO_PORT ?? 8100) };
}

function venvPython(root, platform) {
  return platform === "win32"
    ? path.join(root, ".venv", "Scripts", "python.exe")
    : path.join(root, ".venv", "bin", "python");
}

/** The main checkout's folder, from `git rev-parse --git-common-dir` (its parent), or null when git cannot say. */
export function gitCommonCheckout(root = repoRoot) {
  try {
    const out = execFileSync("git", ["rev-parse", "--git-common-dir"], {
      cwd: root,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    });
    return path.dirname(path.resolve(root, out.trim()));
  } catch {
    return null;
  }
}

/**
 * Where the project's Python is. Order: DASHBOARD_PYTHON, this checkout's .venv, the main checkout's .venv (what makes
 * it work inside a worktree). Everything outside is injectable so the order can be unit-tested.
 * @returns {{ path: string, source: "DASHBOARD_PYTHON" | "repo .venv" | "main checkout .venv" }}
 */
export function findPython({
  env = process.env,
  root = repoRoot,
  exists = existsSync,
  commonCheckout = gitCommonCheckout,
  platform = process.platform,
} = {}) {
  const override = env.DASHBOARD_PYTHON;
  if (override) return { path: override, source: "DASHBOARD_PYTHON" };
  const own = venvPython(root, platform);
  if (exists(own)) return { path: own, source: "repo .venv" };
  const main = commonCheckout(root);
  if (main !== null) {
    const candidate = venvPython(main, platform);
    if (exists(candidate)) return { path: candidate, source: "main checkout .venv" };
  }
  throw new Error(`No Python found. Set DASHBOARD_PYTHON, or create ${own} (or the main checkout's .venv).`);
}

/** Environment for the demo server (CORS dev origins for both loopback spellings of the Vite URL). */
export function demoServerEnv({ vitePort, demoPort }, base = process.env) {
  return {
    ...base,
    DASHBOARD_PORT: String(demoPort),
    DASHBOARD_DEV_ORIGINS: `http://localhost:${vitePort},http://127.0.0.1:${vitePort}`,
  };
}

/** Environment for Vite: the port and the demo server as the API. */
export function viteEnv({ vitePort, demoPort }, base = process.env) {
  return { ...base, VITE_PORT: String(vitePort), VITE_API_BASE: `http://127.0.0.1:${demoPort}` };
}

/** Kills a process and everything it started, by PID (never by image name). */
export function killTree(pid) {
  if (pid === undefined) return;
  if (process.platform === "win32") {
    spawnSync("taskkill", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore" });
  } else {
    try {
      process.kill(pid, "SIGKILL");
    } catch {
      /* already gone */
    }
  }
}
