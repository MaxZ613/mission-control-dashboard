// 5.2 TQ: `node scripts/queued.mjs [--cores N] <label> <command...>` runs the command (through the shell) while holding
// the heavy-run slot, and exits with its code. `pnpm verify` is this around its steps (package.json). 5.3 E4 fix 1:
// --cores is what the command uses (without it, the whole budget: the old one slot).
import { spawn } from "node:child_process";
import { lowerPriority, parseQueuedArgs, takeSlot } from "./test-queue.mjs";

const usage = "usage: node scripts/queued.mjs [--cores N] <label> <command...>\n";
let parsed;
try {
  parsed = parseQueuedArgs(process.argv.slice(2));
} catch (error) {
  process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n${usage}`);
  process.exit(2);
}
const { cores, label, command } = parsed;
if (!label || command.length === 0) {
  process.stderr.write(usage);
  process.exit(2);
}
lowerPriority();
takeSlot(label, { cores });
const child = spawn(command.join(" "), { stdio: "inherit", shell: true });
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => child.kill(signal)); // the steps stop with the wrapper
child.on("exit", (code, signal) => process.exit(code ?? (signal ? 1 : 0)));
