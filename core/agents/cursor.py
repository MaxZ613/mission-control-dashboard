"""A source file's read position, kept in the store in the same transaction as the events it produced."""

import hashlib
import json
from dataclasses import dataclass, field

HEAD_BYTES = 4096


def head_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


@dataclass(frozen=True)
class Cursor:
    cursor_id: str  # opaque (a salted hash of the file's relative path): the path itself is never stored
    source_kind: str
    file_index: str  # "<volume serial>:<file id>"; a replaced file gets a new one
    size: int
    mtime_ns: int
    head_hash: str  # hash of the file's first head_len bytes (at most 4 KB): detects a rewrite that keeps the size
    head_len: int
    offset: int  # byte offset of the first line NOT yet turned into events (a held-back partial line starts here)
    extra: dict = field(default_factory=dict)  # adapter state: runs already started, pending run info, skip flag

    def extra_json(self) -> str:
        return json.dumps(self.extra, separators=(",", ":"), sort_keys=True)
