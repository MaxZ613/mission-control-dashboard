"""Synthetic Claude Code transcript fixtures for the agents tests and tools/agents_dry_run.py.

Everything here is written by hand or generated: no line is copied from a real transcript. The shapes follow
docs/v3-agents-exploration.md section 1.2 (record types, the split-assistant trap, subagent files, permission decisions).
Content fields hold obvious synthetic text. The canary builders fill content and some metadata strings with planted secrets.
"""

import hashlib
import json
import string
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
PROJECT = "C--synthetic-project"
SESSION = "11111111-1111-4111-8111-111111111111"
SESSION2 = "22222222-2222-4222-8222-222222222222"
SESSION3 = "33333333-3333-4333-8333-333333333333"
AGENT = "a1b2c3d4e5f60718"
SYNTH_TEXT = "SYNTHETIC CONTENT never stored"


def uid(n: int) -> str:
    return str(uuid.UUID(int=max(n, 0)))


def req_id(message_id: str) -> str:
    """A production-shaped request id (req_011C + 20 base62 characters), derived from the message id."""
    alphabet = string.ascii_letters + string.digits
    digest = hashlib.sha256(message_id.encode()).digest()
    return "req_011C" + "".join(alphabet[b % 62] for b in digest[:20])


def at(seconds: float, day_offset: int = 0) -> str:
    moment = BASE + timedelta(seconds=seconds, days=day_offset)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def envelope(rtype, n, t, session=SESSION, version="2.1.321", **extra) -> dict:
    rec = {"type": rtype, "uuid": uid(n), "parentUuid": uid(n - 1), "sessionId": session, "timestamp": at(t),
           "cwd": "C:\\synthetic\\project", "gitBranch": "feature/synthetic", "version": version,
           "entrypoint": "claude-desktop", "userType": "external", "isSidechain": False, "slug": "synthetic-slug"}
    rec.update(extra)
    return rec


def usage(i=10, o=5, cr=100, cw=20) -> dict:
    return {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
            "service_tier": "standard", "speed": "standard"}


def assistant(n, t, message_id, blocks=None, *, stop=None, model="claude-sonnet-5-5", use=None, session=SESSION,
              version="2.1.321", **extra) -> dict:
    blocks = blocks if blocks is not None else [{"type": "text", "text": SYNTH_TEXT}]
    message = {"id": message_id, "model": model, "role": "assistant", "content": blocks, "stop_reason": stop,
               "usage": use if use is not None else usage(), "type": "message"}
    extra.setdefault("requestId", req_id(message_id))
    return envelope("assistant", n, t, session, version, message=message, **extra)


def tool_use(tool_id, name="Bash") -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": {"command": "echo synthetic"}}


def user_prompt(n, t, session=SESSION, version="2.1.321") -> dict:
    return envelope("user", n, t, session, version, message={"role": "user", "content": SYNTH_TEXT})


def tool_result(n, t, tool_id, *, is_error=False, decision=None, session=SESSION, extra_top=None) -> dict:
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": "synthetic output", "is_error": is_error}
    rec = envelope("user", n, t, session, message={"role": "user", "content": [block]},
                   toolUseResult={"stdout": "synthetic", "stderr": "", "interrupted": False})
    if decision:
        rec["permissionDecision"] = decision
    rec.update(extra_top or {})
    return rec


def api_request(n, t, shape="0123456789abcdef", session=SESSION) -> dict:
    return envelope("api-request", n, t, session, shapeHash=shape, params={"model": "x", "max_tokens": 1})


def api_error(n, t, attempt=1, status=429, session=SESSION) -> dict:
    return envelope("system", n, t, session, subtype="api_error", retryAttempt=attempt, maxRetries=10, retryInMs=2000,
                    error={"status": status, "message": "synthetic error text"}, level="error")


def write_jsonl(path: Path, records, *, newline="\n", final_newline=True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = newline.join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records)
    path.write_bytes((text + (newline if final_newline else "")).encode("utf-8"))
    return path


def append_jsonl(path: Path, records, *, final_newline=True) -> None:
    text = "\n".join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records)
    with open(path, "ab") as handle:
        handle.write((text + ("\n" if final_newline else "")).encode("utf-8"))


def main_path(root: Path, session=SESSION, project=PROJECT) -> Path:
    return root / "projects" / project / f"{session}.jsonl"


def sub_path(root: Path, agent=AGENT, session=SESSION, project=PROJECT) -> Path:
    return root / "projects" / project / session / "subagents" / f"agent-{agent}.jsonl"


def session_records(session=SESSION, base=0) -> list[dict]:
    """One session: a prompt, an API request, a response split over three records (same message.id and usage), a Bash
    tool call with a permission decision, a final answer, a retried API error, plus record types that must be ignored."""
    n = base
    return [
        {"type": "queue-operation", "operation": "enqueue", "content": SYNTH_TEXT, "timestamp": at(0.5)},
        user_prompt(n + 1, 1, session),
        api_request(n + 2, 1.5, session=session),
        assistant(n + 3, 2, "msg_01XFDUDYJgAACzvnptvVoYEL", [{"type": "thinking", "thinking": SYNTH_TEXT}], session=session),
        assistant(n + 4, 2.1, "msg_01XFDUDYJgAACzvnptvVoYEL", [{"type": "text", "text": SYNTH_TEXT}], session=session),
        assistant(n + 5, 2.2, "msg_01XFDUDYJgAACzvnptvVoYEL", [tool_use("toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5")], stop="tool_use", session=session),
        tool_result(n + 6, 3, "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", session=session,
                    decision={"decision": "allow", "source": "user", "reasonType": "prompt", "grantScope": "once"}),
        api_error(n + 7, 3.5, 1, session=session),
        api_error(n + 8, 3.6, 2, session=session),
        assistant(n + 9, 4, "msg_01Hx7kQ2mN9pR4sT6vW8yZ3b", stop="end_turn", use=usage(30, 8, 200, 0), session=session),
        envelope("system", n + 10, 4.1, session, subtype="stop_hook_summary", content=SYNTH_TEXT),
        {"type": "attachment", "attachment": {"type": "x", "content": SYNTH_TEXT}, "timestamp": at(4.2)},
        {"type": "custom-title", "customTitle": "SYNTHETIC TITLE", "sessionId": session},
        {"type": "brand-new-record-type", "payload": SYNTH_TEXT, "timestamp": at(4.3)},
    ]


def subagent_records(session=SESSION, agent=AGENT, base=100) -> list[dict]:
    recs = [
        assistant(base + 1, 10, "msg_01Pq8rS5tU2vW9xY3zA6bC4d", [tool_use("toolu_01Jk4mL8nP2qR6sT9uV3wX5yZ7", "Read")], stop="tool_use", session=session,
                  isSidechain=True, agentId=agent),
        assistant(base + 2, 11, "msg_01Zk3mN7pQ1rT5vX9yB2cD6e", stop="end_turn", use=usage(7, 3, 50, 0), session=session,
                  isSidechain=True, agentId=agent),
    ]
    return recs


def write_meta(root: Path, agent=AGENT, session=SESSION, *, finished=True, project=PROJECT, **over) -> Path:
    meta = {"agentType": "general-purpose", "description": SYNTH_TEXT, "toolUseId": "toolu_01Bc5dE9fG3hJ7kM2nP4qR8sT6", "spawnDepth": 1,
            "model": "claude-haiku-5-5", "finished": finished, "isBuiltIn": True}
    meta.update(over)
    path = sub_path(root, agent, session, project).with_name(f"agent-{agent}.meta.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta), encoding="utf-8")
    return path


def build_tree(root: Path) -> Path:
    """The standard synthetic tree: a session with a subagent, a second session on another CLI version, and neighbours
    that must never be opened (tool-results, a .key file, file-history, memory)."""
    write_jsonl(main_path(root), session_records())
    write_jsonl(sub_path(root), subagent_records())
    write_meta(root)
    older = [r | {"version": "2.1.309"} for r in session_records(SESSION2, base=200)]
    write_jsonl(main_path(root, SESSION2), older)
    for forbidden in (
        root / "projects" / PROJECT / SESSION / "tool-results" / "out.txt",
        root / "projects" / PROJECT / SESSION / "file-history" / "x.jsonl",
        root / "projects" / PROJECT / "memory" / "notes.jsonl",
        root / "sessions" / "123.json",
        root / "sessions" / "123.abc.key",
        root / ".credentials.json",
    ):
        forbidden.parent.mkdir(parents=True, exist_ok=True)
        forbidden.write_text("FORBIDDEN-DO-NOT-READ", encoding="utf-8")
    return root


# --- planted secrets ----------------------------------------------------------------------------------------------------
CANARIES = {
    "openai": "sk" + "-CANARYabcdefghi" "jklmnop0123456789",
    "google": "AI" + "zaCANARYabcdefghij" "klmnopqrstuvwxyz012",
    "github": "gh" + "p_CANARYabcdefghijk" "lmnopqrstuvwxyz0123",
    "slack": "xo" + "xb-CANARY-1234567890-abcdef",
    "aws": "AK" + "IACANARYCANARY1234",
    "jwt": "eyJhbGciOiJIUzI1NiJ9CANARY." + "eyJzdWIiOiJjYW5hcnkifQCANARY.CANARYsignature",
    "pem": "-----BEGIN " + "RSA PRIVATE KEY-----CANARYPEMBODY--" "---END RSA PRIVATE KEY-----",
    "email": "canary.person@canary.example.org",
    "bearer": "Be" "arer CANARYtokenvalue123456",
    "pa" "ssword": "password=CANARYhunter2",
    "path": "C:\\Users\\someone\\canary\\secret-project\\.env",
    "hex": "9f86d081884c7d65" "9a2feaa0c55ad015" "a3bf4f1b2b0b822c" "d15d6c15b0f00a08",
    "b64": "Zm9vYmFyQ0FOQVJZQmFzZTY0U2Vj" "cmV0S2V5VmFsdWUxMjM0NTY3ODkw",
}
CANARY_MARKERS = ("CANARY", "canary", "9f86d081884c7d659a2f", "Zm9vYmFyQ0FOQVJZ", "secret-project", "Acme", "acme")
# WORD-SHAPED canaries: no key, no address, no path, nothing a redaction rule would flag. They are plain words that pass
# every character-set check, so only closed enums, hashing and "other" keep them out of the store.
WORDS = {"codename": "AcmeMergerCodename", "kebab": "acme-merger-due-diligence", "rule": "projectAcmeSecretRule",
         "tool": "AcmeMergerCodenameTool", "mcp": "mcp__acme-merger__due_diligence"}


def canary_text() -> str:
    return " | ".join(CANARIES.values())


def canary_records(session=SESSION2, base=300) -> list:
    """Records with canaries in every content field, in some metadata strings, and malformed ones that carry canaries."""
    blob = canary_text()
    return [
        envelope("user", base + 1, 1, session, message={"role": "user", "content": blob},
                 cwd=CANARIES["path"], gitBranch=CANARIES["email"]),
        api_request(base + 2, 1.5, shape=CANARIES["openai"], session=session),  # not hex: must be dropped, not stored
        assistant(base + 3, 2, "msg_" + CANARIES["hex"], [
            {"type": "thinking", "thinking": blob}, {"type": "text", "text": blob},
            tool_use("toolu_" + CANARIES["openai"], CANARIES["aws"]),
            tool_use("toolu_01Ld6eF0gH4iK8mN3oQ5rS9tU1", "mcp__" + CANARIES["email"]),
        ], stop="tool_use", model=CANARIES["github"], session=session, error=blob, requestId=CANARIES["jwt"]),
        tool_result(base + 4, 3, "toolu_" + CANARIES["openai"], session=session, decision={
            "decision": CANARIES["password"], "source": CANARIES["path"], "reasonType": CANARIES["pem"],
            "ruleSource": "Bash(" + CANARIES["bearer"] + ")", "grantScope": CANARIES["email"],
            "reasonCode": CANARIES["slack"], "extra": blob}, extra_top={"toolDenialKind": CANARIES["google"]}),
        envelope("system", base + 5, 3.5, session, subtype="api_error", retryAttempt=CANARIES["b64"], maxRetries=3,
                 apiErrorStatus=CANARIES["jwt"], content=blob, error={"status": CANARIES["path"], "message": blob}),
        assistant(base + 6, 4, "msg_01Wn2bV4cX6zA8dF1gH3jK5l", [{"type": "text", "text": blob}], stop="end_turn", session=session,
                  version=CANARIES["slack"]),
        assistant(base + 10, 4.5, "msg_01Ym3cW5dX7aB9eG2hJ4kL6n", [tool_use("toolu_01Mn7fG1hJ5kL9nP4qR6sT8uV2", WORDS["tool"]),
                                                                    tool_use("toolu_01Np8gH2iK6lM0oQ5rS7tU9vW3", WORDS["mcp"])],
                  stop="tool_use", model=WORDS["codename"], session=session),
        tool_result(base + 11, 4.6, "toolu_01Mn7fG1hJ5kL9nP4qR6sT8uV2", session=session, decision={
            "decision": WORDS["codename"], "source": WORDS["kebab"], "reasonType": WORDS["codename"],
            "ruleSource": WORDS["rule"], "grantScope": WORDS["kebab"], "reasonCode": WORDS["rule"]},
            extra_top={"toolDenialKind": WORDS["codename"]}),
        envelope("user", base + 12, 4.7, session, message={"role": "user", "content": SYNTH_TEXT}, entrypoint=WORDS["kebab"]),
        # malformed: not JSON, truncated JSON, a JSON array, deep nesting, a bad timestamp, a wrong-typed message
        "{not json " + blob,
        '{"type":"assistant","message":{"id":"' + CANARIES["openai"],
        json.dumps([blob]),
        "[" * 5000 + blob,
        json.dumps(envelope("assistant", base + 7, 5, session, message=blob, timestamp=blob)),
        json.dumps(envelope("assistant", base + 8, 6, session, message={"id": ["x", blob], "usage": blob,
                                                                        "content": blob, "model": {"a": blob}})),
        json.dumps(envelope("user", base + 9, 7, session, message={"content": [blob, {"type": "tool_result",
                                                                                       "tool_use_id": {"x": blob}}]},
                            permissionDecision=blob, toolUseResult=blob)),
    ]


def canary_tree(root: Path) -> Path:
    write_jsonl(main_path(root, SESSION2), canary_records())
    write_jsonl(sub_path(root, AGENT, SESSION2), subagent_records(SESSION2, AGENT, 400))
    write_meta(root, AGENT, SESSION2, agentType=CANARIES["email"], model=CANARIES["github"], toolUseId=CANARIES["jwt"],
               description=canary_text())
    sub2 = "b2c3d4e5f6a70819"  # a second subagent whose type is a word-shaped project name
    write_jsonl(sub_path(root, sub2, SESSION2), subagent_records(SESSION2, sub2, 450))
    write_meta(root, sub2, SESSION2, agentType=WORDS["kebab"], model=WORDS["codename"])
    return root
