import path from "node:path";
import { describe, expect, it } from "vitest";
import { demoServerEnv, findPython, ports, viteEnv } from "./lib.mjs";

const root = path.resolve("/repo/wt");
const own = path.join(root, ".venv", "Scripts", "python.exe");
const main = path.resolve("/repo/main");
const mainPy = path.join(main, ".venv", "Scripts", "python.exe");
const base = { root, platform: "win32" as const, commonCheckout: () => main };

describe("findPython", () => {
  it("prefers DASHBOARD_PYTHON, then this checkout's .venv, then the main checkout's .venv", () => {
    const everything = () => true;
    expect(
      findPython({ ...base, env: { DASHBOARD_PYTHON: "C:/py/python.exe" }, exists: everything }),
    ).toEqual({
      path: "C:/py/python.exe",
      source: "DASHBOARD_PYTHON",
    });
    expect(findPython({ ...base, env: {}, exists: everything })).toEqual({ path: own, source: "repo .venv" });
    expect(findPython({ ...base, env: {}, exists: (p) => p === mainPy })).toEqual({
      path: mainPy,
      source: "main checkout .venv",
    });
  });

  it("explains itself when nothing is found, with git unavailable, and on posix paths", () => {
    expect(() => findPython({ ...base, env: {}, exists: () => false })).toThrow(/DASHBOARD_PYTHON/);
    expect(() => findPython({ ...base, env: {}, exists: () => false, commonCheckout: () => null })).toThrow(
      /No Python/,
    );
    const posix = findPython({
      root,
      platform: "linux",
      env: {},
      exists: (p) => p.endsWith(path.join(".venv", "bin", "python")),
      commonCheckout: () => null,
    });
    expect(posix.source).toBe("repo .venv");
  });
});

describe("environment wiring", () => {
  it("passes the Vite origins to the demo server and the demo URL to Vite, with the documented defaults", () => {
    expect(ports({})).toEqual({ vitePort: 5173, demoPort: 8100 });
    const p = ports({ VITE_PORT: "5174", DEMO_PORT: "8101" });
    expect(p).toEqual({ vitePort: 5174, demoPort: 8101 });
    const demo = demoServerEnv(p, {});
    expect(demo["DASHBOARD_PORT"]).toBe("8101");
    expect(demo["DASHBOARD_DEV_ORIGINS"]).toBe("http://localhost:5174,http://127.0.0.1:5174");
    expect(viteEnv(p, {})).toMatchObject({ VITE_PORT: "5174", VITE_API_BASE: "http://127.0.0.1:8101" });
  });
});
