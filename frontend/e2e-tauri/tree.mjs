// Process-tree logic of the Tauri end-to-end scripts, kept pure so it can be unit-tested on a hand-made table.
// A table row is { ProcessId, ParentProcessId, Name, CommandLine, Created } with Created in epoch milliseconds.
// Windows reuses PIDs, so a ParentProcessId alone proves nothing: a process is only a child of a parent that
// already existed when the child was created (child.Created >= parent.Created). Rows without a creation time are
// never trusted.

/** The root plus every descendant that passes the creation-time check. `root` is a row, not just a PID. */
export function descendants(table, root) {
  const found = new Map([[root.ProcessId, root]]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const p of table) {
      const parent = found.get(p.ParentProcessId);
      if (!parent || found.has(p.ProcessId)) continue;
      if (typeof p.Created !== "number" || typeof parent.Created !== "number" || p.Created < parent.Created)
        continue;
      found.set(p.ProcessId, p);
      grew = true;
    }
  }
  return found;
}

/**
 * The backend's tree: the app's own children running the backend script, and their trusted descendants. `script` is
 * the demo server by default (the debug checks); the release checks pass /(^|[\\/ "])server\.py/ for the real one.
 */
export function backendTreeFrom(table, appPid, script = /demo_server\.py/) {
  const app = table.find((p) => p.ProcessId === appPid);
  if (!app) return { rootPids: [], pids: [], names: [] };
  const roots = [...descendants(table, app).values()].filter(
    (p) => p.ParentProcessId === appPid && script.test(p.CommandLine ?? ""),
  );
  const found = new Map();
  for (const r of roots) for (const [pid, row] of descendants(table, r)) found.set(pid, row);
  return {
    rootPids: roots.map((r) => r.ProcessId),
    pids: [...found.keys()],
    names: [...found.values()].map((p) => p.Name),
  };
}

/** PowerShell 5.1's ConvertTo-Json leaves some control characters raw inside strings (seen in another program's
 * command line during the stage 4 release soak), which JSON.parse refuses. -Compress output has none outside strings,
 * so every raw one is escaped before parsing. Always an array (one process comes back as a bare object). */
export function parseProcessJson(text) {
  const safe = text
    .trim()
    // eslint-disable-next-line no-control-regex -- matching control characters is the point
    .replace(/[\u0000-\u001f]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  const rows = JSON.parse(safe);
  return Array.isArray(rows) ? rows : [rows];
}
