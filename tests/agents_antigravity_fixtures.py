"""Synthetic Antigravity trees for the A6 tests. Written by hand from the SHAPES in docs/v3-agents-exploration.md section 2 and
the A6 shape probe (key names and types only): never copied from a real record.

A tree holds conversations, subagent files, a conversation_summaries.db with every column the probe saw (title, preview,
workspace_uris, agent_name, raw_summary... full of canaries), the FTS table and conversation_parents, and the forbidden
neighbours (daemon/hub_*.json with a CSRF token, conversations/*.db, messages/, steps/*/output.txt, transcript_full.jsonl,
logs/chunks/, antigravity_state.pbtxt, presence/, config/, scratch/) that the adapter must never open.
"""

import contextlib
import json
import sqlite3
import uuid
from pathlib import Path

from agents_fixtures import CANARIES, canary_text

SYNTH = "SYNTHETIC ANTIGRAVITY CONTENT never stored"
FORBIDDEN = "FORBIDDEN-ANTIGRAVITY-DO-NOT-READ"
MARKERS = ("CANARY", "canary", "9f86d081884c7d659a2f", "Zm9vYmFyQ0FOQVJZ", "secret-project", "SYNTHETIC", FORBIDDEN,
           "run_command", "view_file", "browser_subagent", "AcmeAgent", "DECOY")


def conv_id(n: int) -> str:
    return str(uuid.UUID(int=0xA6000000 + n))


CONV1, CONV2, CONV3, CONV4, CONV5 = (conv_id(n) for n in (1, 2, 3, 4, 5))
BASE = "2026-11-16T10:00:{:02d}Z"


def ts(second: int) -> str:
    return BASE.format(second)


def stored_ts(second: int) -> str:
    return f"2026-11-16T10:00:{second:02d}.000Z"


def step(index: int, stype: str, *, status="DONE", source="MODEL", second=None, tokens=None, tools=(), content=SYNTH,
         thinking=None, error=None, **extra) -> dict:
    rec = {"step_index": index, "source": source, "type": stype, "status": status,
           "created_at": ts(index if second is None else second), "content": content}
    if tokens is not None:
        rec["input_tokens"], rec["cache_read_tokens"], rec["output_tokens"] = tokens
    if tools:
        rec["tool_calls"] = [{"name": name, "args": {"CommandLine": canary_text(), "Cwd": CANARIES["path"]}} for name in tools]
    if thinking is not None:
        rec["thinking"] = thinking
    if error is not None:
        rec["error"] = error
    rec.update(extra)
    return rec


def transcript_path(root: Path, conv: str) -> Path:
    return root / "brain" / conv / ".system_generated" / "logs" / "transcript.jsonl"


def write_steps(root: Path, conv: str, steps: list, *, tail: bytes = b"") -> Path:
    path = transcript_path(root, conv)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(json.dumps(s).encode() + b"\n" for s in steps) + tail)
    return path


def write_subagent(root: Path, parent: str, child: str, *, state="SUBAGENT_STATE_ALIVE", type_name="browser_subagent",
                   spawn=1, **extra) -> Path:
    path = root / "brain" / parent / ".system_generated" / "subagents" / f"{child}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"conversationId": child, "subagentDescriptor": {"typeName": type_name, "role": canary_text()},
           "state": state, "spawnStepIndex": spawn, "workspaceUris": [f"file:///{CANARIES['path']}"]}
    doc.update(extra)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


CONV1_STEPS = [
    step(0, "USER_INPUT", source="USER_EXPLICIT", content=canary_text()),
    step(1, "PLANNER_RESPONSE", tokens=(1000, 4000, 200), tools=("run_command", "view_file"), thinking=canary_text(),
         content=canary_text()),
    step(2, "GENERIC", status="RUNNING"),  # a step left RUNNING mid-file (the probe saw 427 of these, never as the last line)
    step(3, "GENERIC"),
    step(4, "CHECKPOINT", source="SYSTEM", tokens=(50000, 0, 3000), content=canary_text()),  # its own model call
    step(5, "PLANNER_RESPONSE", tokens=(2000, 5000, 300)),
    step(6, "ERROR_MESSAGE", source="SYSTEM", status="ERROR", error=canary_text(), content=canary_text()),
    step(7, "PLANNER_RESPONSE", tokens=(10, 0, 5)),
]
CONV1_USAGE = {1: (1000, 4000, 200), 4: (50000, 0, 3000), 5: (2000, 5000, 300), 7: (10, 0, 5)}


def invoke(model, type_name="research", *, role=None, **args) -> dict:
    """An invoke_subagent call as Antigravity writes it: every arg a JSON-encoded string. Only Model and TypeName may be
    read; Role, Prompt, Workspace and anything else carry canaries."""
    doc = {"Model": model, "TypeName": type_name, "Role": role if role is not None else canary_text(),
           "Prompt": canary_text(), "Workspace": CANARIES["path"], **args}
    return {"name": "invoke_subagent", "args": {k: json.dumps(v) for k, v in doc.items() if v is not None}}
CONV1_STEPS[1]["tool_calls"].append(invoke("flash"))  # spawns CONV2 (spawnStepIndex 1) as flash
CONV2_STEPS = [step(0, "USER_INPUT", source="SYSTEM", second=20),
               step(1, "PLANNER_RESPONSE", tokens=(100, 0, 10), second=21, tool_calls=[invoke("inherit", "self")])]
CONV3_STEPS = [step(0, "PLANNER_RESPONSE", tokens=(5, 0, 1), second=30, tools=("browser_subagent",))]
CONV5_STEPS = [step(0, "USER_INPUT", source="USER_EXPLICIT", second=40),
               step(1, "PLANNER_RESPONSE", status="ERROR", tokens=(7, 0, 1), tools=("run_command",), second=41,
                    error=canary_text())]

FULL_COLUMNS = ("conversation_id", "title", "preview", "step_count", "last_modified_time", "workspace_uris", "status",
                "source", "project_id", "agent_name", "parent_conversation_id", "nesting_depth", "battle_id",
                "winning_conversation_id", "not_fully_idle", "killed", "last_user_input_time",
                "last_user_input_step_index", "app_data_dir", "raw_summary", "group_id")
IDLE = "CASCADE_RUN_STATUS_IDLE"


def summary_row(conv, *, parent="", depth=0, status=IDLE, killed=0, not_fully_idle=0,
                modified="2026-11-16 10:01:00.1234567+00:00") -> dict:
    blob = canary_text()
    return {"conversation_id": conv, "title": blob, "preview": blob, "step_count": 3, "last_modified_time": modified,
            "workspace_uris": f"file:///{CANARIES['path']}", "status": status, "source": "CANARY_SOURCE",
            "project_id": "canary-project", "agent_name": "AcmeAgent canary", "parent_conversation_id": parent,
            "nesting_depth": depth, "battle_id": "", "winning_conversation_id": "", "not_fully_idle": not_fully_idle,
            "killed": killed, "last_user_input_time": "2026-11-16 10:00:00+00:00", "last_user_input_step_index": 0,
            "app_data_dir": CANARIES["path"], "raw_summary": blob, "group_id": ""}


DEFAULT_ROWS = [
    summary_row(CONV1),
    summary_row(CONV2, parent=CONV1, depth=1),
    summary_row(CONV3, parent=CONV2, depth=2, killed=1),
    summary_row(CONV4, modified="2026-11-15 09:00:00+00:00"),  # a row with no brain folder: the DB alone is the run
    summary_row(CONV5),
]


def write_db(root: Path, rows=None, *, columns=FULL_COLUMNS, rename: dict | None = None, fts=True) -> Path:
    path = root / "conversation_summaries.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    rows = DEFAULT_ROWS if rows is None else rows
    rename = rename or {}
    names = [rename.get(c, c) for c in columns]
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(f"CREATE TABLE conversation_summaries ({', '.join(chr(34) + n + chr(34) for n in names)})")
        for row in rows:
            conn.execute(f"INSERT INTO conversation_summaries VALUES ({', '.join('?' for _ in columns)})",
                         [row.get(c) for c in columns])
        if fts:
            conn.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(user_body, agent_body)")
            conn.execute("INSERT INTO conversations_fts VALUES (?, ?)", (canary_text(), FORBIDDEN))
            conn.execute("CREATE TABLE conversation_parents (child TEXT, parent TEXT, note TEXT)")
            conn.execute("INSERT INTO conversation_parents VALUES (?, ?, ?)", (CONV2, CONV1, FORBIDDEN))
        conn.commit()
    return path


def write_forbidden(root: Path, decoy: Path | None = None) -> list[Path]:
    """Neighbours the adapter must never open. Each holds FORBIDDEN text (and, for the hub file, a CSRF-token shape)."""
    gen = root / "brain" / CONV1 / ".system_generated"
    files = {
        root / "daemon" / "hub_51234.json": json.dumps({"pid": 1, "httpPort": 51234, "csrfToken": FORBIDDEN}),
        root / "antigravity_state.pbtxt": f'last_selected_agent_model: "gemini-3.1-pro-preview" # {FORBIDDEN}',
        root / "presence" / "x.lock": FORBIDDEN,
        root / "config" / "rules" / "pipeline_telemetry.md": FORBIDDEN,
        root / "scratch" / "pipeline.log": FORBIDDEN,
        root / "annotations" / "a.json": FORBIDDEN,
        gen / "messages" / "m1.json": json.dumps({"content": FORBIDDEN}),
        gen / "steps" / "1" / "output.txt": FORBIDDEN,
        gen / "logs" / "transcript_full.jsonl": json.dumps(step(99, "PLANNER_RESPONSE", tokens=(9, 9, 9), content=FORBIDDEN)) + "\n",
        # a chunk copy of a real step: must never be read, so it can never be counted twice
        gen / "logs" / "chunks" / "0" / "00000001.jsonl": json.dumps(CONV1_STEPS[1]) + "\n",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    convdb = root / "conversations" / f"{CONV1}.db"
    convdb.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(convdb)) as conn:
        conn.execute("CREATE TABLE gen_metadata (data BLOB)")
        conn.execute("INSERT INTO gen_metadata VALUES (?)", (FORBIDDEN.encode(),))
        conn.commit()
    return [*files, convdb]


def build_tree(root: Path, *, db=True, forbidden=True) -> Path:
    write_steps(root, CONV1, CONV1_STEPS)
    write_steps(root, CONV2, CONV2_STEPS)
    write_steps(root, CONV3, CONV3_STEPS)
    write_steps(root, CONV5, CONV5_STEPS)
    write_subagent(root, CONV1, CONV2)
    write_subagent(root, CONV2, CONV3, state="SUBAGENT_STATE_KILLED", type_name="AcmeAgent")
    if db:
        write_db(root)
    if forbidden:
        write_forbidden(root)
    return root
