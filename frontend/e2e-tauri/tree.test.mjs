// Run with: node --test e2e-tauri   (run.mjs does it first)
import assert from "node:assert/strict";
import { test } from "node:test";
import { backendTreeFrom, descendants, parseProcessJson } from "./tree.mjs";

const row = (ProcessId, ParentProcessId, Created, CommandLine = "", Name = "x.exe") => ({
  ProcessId,
  ParentProcessId,
  Created,
  CommandLine,
  Name,
});

test("the backend tree is the demo server's launcher and its interpreter", () => {
  const table = [
    row(100, 1, 1000),
    row(200, 100, 1100, "python tools/demo_server.py"),
    row(300, 200, 1200, "python tools/demo_server.py"),
    row(900, 100, 1100, "msedgewebview2"),
  ];
  assert.deepEqual(backendTreeFrom(table, 100).pids.sort(), [200, 300]);
});

test("a reused PID whose 'child' is older than its parent is excluded", () => {
  const table = [
    row(100, 1, 1000),
    row(200, 100, 1100, "python tools/demo_server.py"),
    row(300, 200, 1200),
    row(500, 100, 500, "python tools/demo_server.py"), // claims the app as parent but is older than the app
    row(600, 200, 900, "GitHubDesktop.exe"), // claims the launcher as parent but is older than it
    row(700, 600, 950, "GitHubDesktop.exe"), // child of the stale one
  ];
  const tree = backendTreeFrom(table, 100);
  assert.deepEqual(tree.pids.sort(), [200, 300]);
  assert.deepEqual(tree.rootPids, [200]);
});

test("rows without a creation time are never trusted", () => {
  const table = [
    row(100, 1, 1000),
    row(200, 100, undefined, "demo_server.py"),
    row(300, 100, 1100, "demo_server.py"),
    row(400, 300, null),
  ];
  assert.deepEqual(backendTreeFrom(table, 100).pids.sort(), [300]);
  assert.deepEqual([...descendants(table, table[0]).keys()].sort(), [100, 300]);
});

test("an app that is not in the table has an empty tree", () => {
  assert.deepEqual(backendTreeFrom([row(1, 0, 1)], 999), { rootPids: [], pids: [], names: [] });
});

test("the script pattern picks the real server, and ignores the demo server", () => {
  const table = [
    row(100, 1, 1000),
    row(200, 100, 1100, '"C:/x/python.exe" server.py --exit-on-stdin-eof'),
    row(300, 200, 1200, "python.exe server.py"),
    row(400, 100, 1100, "python tools/demo_server.py"),
  ];
  const real = /(^|[\\/ "])server\.py/;
  assert.deepEqual(backendTreeFrom(table, 100, real).pids.sort(), [200, 300]);
  assert.deepEqual(backendTreeFrom(table, 100).pids.sort(), [400]);
});

test("a process table with raw control characters in a command line still parses", () => {
  const raw = `a${String.fromCharCode(1)}b${String.fromCharCode(9)}c${String.fromCharCode(10)}d`;
  const text = `[{"ProcessId":7,"ParentProcessId":1,"Name":"x.exe","CommandLine":"${raw}"}]\r\n`;
  assert.throws(() => JSON.parse(text)); // what the soak hit
  const rows = parseProcessJson(text);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].CommandLine, raw);
  assert.deepEqual(parseProcessJson('{"ProcessId":1}\n'), [{ ProcessId: 1 }]);
});
