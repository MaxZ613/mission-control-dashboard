// `pnpm demo`: the demo backend (tools/demo_server.py) and Vite together, wired for CORS. Ctrl+C stops both.
// With --exit-on-stdin-eof, closing this script's own stdin also stops both (used by tests and supervisors).
import { spawn } from "node:child_process";
import path from "node:path";
import { demoServerEnv, findPython, frontendDir, killTree, ports, repoRoot, viteEnv } from "./lib.mjs";

const p = ports();
const python = findPython();
console.log(
  `Demo: Python = ${python.path} (${python.source}); open http://localhost:${p.vitePort}  (API: http://127.0.0.1:${p.demoPort})`,
);

const demo = spawn(python.path, [path.join("tools", "demo_server.py"), "--exit-on-stdin-eof"], {
  cwd: repoRoot,
  env: { ...demoServerEnv(p), DEMO_LIVE_LOG: "1" }, // the log grows while you watch; the e2e demo stays still
  stdio: ["pipe", "inherit", "inherit"],
});
const viteBin = path.join(frontendDir, "node_modules", "vite", "bin", "vite.js");
const vite = spawn(process.execPath, [viteBin], {
  cwd: frontendDir,
  env: viteEnv(p),
  stdio: ["ignore", "inherit", "inherit"],
});

let stopping = false;
function stop(code) {
  if (stopping) return;
  stopping = true;
  killTree(vite.pid);
  const finish = () => {
    killTree(demo.pid); // the venv python.exe is a launcher: make sure nothing it started survives
    process.exit(code);
  };
  if (demo.exitCode !== null) finish();
  // Graceful first: EOF on stdin makes the demo server run its normal shutdown; the tree kill is the backstop.
  demo.once("exit", finish);
  demo.stdin.end();
  setTimeout(finish, 5000).unref();
}

demo.on("error", (error) => {
  console.error(`Could not start the demo server: ${error.message}`);
  stop(1);
});
demo.stdin.on("error", () => {});
demo.on("exit", (code) => {
  if (!stopping) {
    console.error(`The demo server exited (code ${code}).`);
    stop(1);
  }
});
vite.on("exit", (code) => {
  if (!stopping) {
    console.error(`Vite exited (code ${code}).`);
    stop(1);
  }
});
for (const signal of ["SIGINT", "SIGTERM", "SIGBREAK"]) process.on(signal, () => stop(0));
if (process.argv.includes("--exit-on-stdin-eof")) {
  process.stdin.resume();
  process.stdin.on("end", () => stop(0));
}
