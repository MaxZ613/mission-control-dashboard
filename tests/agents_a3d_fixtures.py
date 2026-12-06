"""Synthetic trees shaped like the enterprise Claude install (%LOCALAPPDATA%\\Claude-3p) for stage 3 A3d's tests.

Nothing here is copied from a real install: the folder layout follows docs/briefs/s3-a3d-claude-3p.md ("What's there"),
the records are the A1/A2 fixture builders', the ledger lines follow the field NAMES and TYPES the brief let us look at.
"""

import json
from pathlib import Path

import agents_a2_fixtures as a2
import agents_fixtures as fx

ACCT, ORG = "a1b2c3d4", "0f1e2d3c"
LEDGER_CANARIES = ("CANARY-origin-AcmeSecret", "CANARY-surface", "claude-canary-secret-model", "CanaryToolName")


def org_dir(base: Path, acct=ACCT, org=ORG) -> Path:
    folder = Path(base) / "local-agent-mode-sessions" / acct / org
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def session_root(base: Path, sid: str, acct=ACCT, org=ORG) -> Path:
    """<base>/local-agent-mode-sessions/<acct>/<org>/<sid>/.claude (created)."""
    root = org_dir(base, acct, org) / sid / ".claude"
    root.mkdir(parents=True, exist_ok=True)
    return root


def write_session(base: Path, sid: str, session: str, *, project=fx.PROJECT, cwd=None, acct=ACCT, org=ORG) -> Path:
    """One agent-mode session: a transcript (the A1 records, with `cwd` replaced when given) under its own .claude."""
    root = session_root(base, sid, acct, org)
    records = fx.session_records(session)
    if cwd is not None:
        records = [dict(r, cwd=cwd) if "cwd" in r else r for r in records]
    fx.write_jsonl(fx.main_path(root, session, project), records)
    return root


def ledger_line(ts_ms: int, *, models=None, error=False, session="local_00000001-0000-4000-8000-000000000001",
                cost=None, **extra) -> dict:
    models = models if models is not None else {
        "anthropic/claude-canary-secret-model-1.0": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 300,
                                                     "cacheWriteTokens": 40, "cacheWrite5mTokens": 30,
                                                     "cacheWrite1hTokens": 10, "webSearchRequests": 1}}
    if cost is not None:
        for entry in models.values():
            entry["cost"] = cost
    line = {"v": 1, "ts": ts_ms, "isError": error, "models": models, "origin": LEDGER_CANARIES[0],
            "surface": LEDGER_CANARIES[1], "sessionId": session, "tools": {LEDGER_CANARIES[3]: 2, "Read": 1}}
    line.update(extra)
    return line


def write_ledger(base: Path, day: str, lines, *, acct=ACCT, org=ORG, final_newline=True) -> Path:
    folder = org_dir(base, acct, org) / "usage-ledger"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{day}.ndjson"
    text = "\n".join(json.dumps(line) if isinstance(line, dict) else line for line in lines)
    path.write_text(text + ("\n" if final_newline else ""), encoding="utf-8")
    return path


def write_index(base: Path, n: int, cli: str, *, acct=ACCT, org=ORG, **kw) -> Path:
    """An agent-mode session index entry (the desktop index's shape), next to the session folders."""
    path = org_dir(base, acct, org) / f"{a2.desktop_id(n)}.json"
    path.write_text(json.dumps(a2.desktop_doc(n, cli, **kw)), encoding="utf-8")
    return path


def write_code_tab(base: Path, n: int, cli: str, **kw) -> Path:
    """A Code-tab index entry directly under <base>/claude-code-sessions/<acct>/<org>/ (Claude-3p, .claude-desktop-lab)."""
    folder = Path(base) / "claude-code-sessions" / "acct-0001" / "org-0001"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{a2.desktop_id(n)}.json"
    path.write_text(json.dumps(a2.desktop_doc(n, cli, **kw)), encoding="utf-8")
    return path


FORBIDDEN_TEXT = "FORBIDDEN-DO-NOT-READ"


def plant_forbidden(base: Path, sid: str, acct=ACCT, org=ORG) -> list[Path]:
    """Every file the brief says is never opened, inside a tree that is otherwise watched."""
    org_path = org_dir(base, acct, org)
    root = session_root(base, sid, acct, org)
    session = root.parent
    paths = [
        Path(base) / "ccd-session-secrets" / "secret.json",
        session / "audit.jsonl",
        session / "host-cwd" / "notes.jsonl",
        session / "outputs" / "result.json",
        session / "uploads" / "upload.jsonl",
        session / "uploads-tmp" / "part.json",
        root / "backups" / "x.jsonl",
        root / "plugins" / "p.json",
        root / "sessions" / "4242.cafebabe.key",
        root / "projects" / fx.PROJECT / fx.SESSION / "tool-results" / "out.txt",
        org_path / "memory" / "m.json",
        org_path / "memory" / "local_00000009-0000-4000-8000-000000000009.json",
        org_path / "cowork_account_settings.json",
        org_path / "scheduled-tasks.json",
        org_path / "session-load-order.idx",
        org_path / "config.json",
        Path(base) / "config.json",
        Path(base) / "claude_desktop_config.json",
        Path(base) / "claude-code" / "cli.js",
        Path(base) / "claude-code-vm" / "local-agent-mode-sessions" / ACCT / ORG / "usage-ledger" / "2026-11-17.ndjson",
        org_path / "usage-ledger" / "notes.txt",
        org_path / "usage-ledger" / "2026-11-17.ndjson.bak",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FORBIDDEN_TEXT, encoding="utf-8")
    return paths
