"""The per-install salt behind every M_ID hash (project label, branch), and the key behind cursor ids.

`hash(value)` is `h:` + the first 16 hex characters of HMAC-SHA256(salt, value). The salt is 32 random bytes in a file next
to the store (created exclusively, mode 0600; the folder's ACL is the real protection on Windows, see paths.py). Tests inject
a fixed salt. Nothing here logs a salt or a hashed value's input.

Two keys live in the file (two lines): the salt, which a wipe may ROTATE, and a cursor key, which never rotates. Cursor ids
(which file is at which byte offset) are derived from the cursor key, so replacing the salt does not make every file look new
and re-ingest what the user just wiped.

Rotation is a two-step protocol so that the file and the store's `salt_id` always match, even across a crash:
prepare_rotation() writes the new salt to `events.salt.new`; the caller commits its database change that records the new
salt id; then commit_rotation() swaps the file in (os.replace is atomic). If the process dies between the two, recover() at the
next start sees the new file's id equal to the store's and finishes the swap, or sees a different id and discards it.
"""

import hashlib
import hmac
import os
import secrets
from pathlib import Path

SALT_FILE = "events.salt"
PENDING_SUFFIX = ".new"
SALT_BYTES = 32
PREFIX = "h:"
DIGEST_CHARS = 16


def _derive_cursor_key(key: bytes) -> bytes:
    return hashlib.sha256(b"cursor-key\x00" + key).digest()


def id_for(key: bytes) -> str:
    return hashlib.sha256(b"salt-id\x00" + key).hexdigest()[:12]


def _write_exclusive(path: Path, key: bytes, cursor_key: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # exclusive: never overwrite a salt
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(key.hex() + "\n" + cursor_key.hex() + "\n")


def _read(path: Path) -> tuple[bytes, bytes | None]:
    lines = path.read_text(encoding="ascii").split()
    return bytes.fromhex(lines[0]), (bytes.fromhex(lines[1]) if len(lines) > 1 else None)


class Salt:
    def __init__(self, key: bytes, path: Path | None = None, cursor_key: bytes | None = None):
        if not isinstance(key, bytes) or len(key) < 16:
            raise ValueError("salt must be at least 16 bytes")
        self._key = key
        self._cursor_key = cursor_key or _derive_cursor_key(key)
        self.path = path
        self._pending: bytes | None = None

    @classmethod
    def fixed(cls, key: bytes = b"test-salt-0123456789abcdef") -> "Salt":
        """An in-memory salt for tests and the dry run (nothing on disk)."""
        return cls(key, None)

    @classmethod
    def load_or_create(cls, directory: Path, *, token_source=secrets.token_bytes) -> "Salt":
        directory = Path(directory)
        path = directory / SALT_FILE
        directory.mkdir(parents=True, exist_ok=True)
        try:
            key, cursor_key = _read(path)
            return cls(key, path, cursor_key)
        except FileNotFoundError:
            pass
        key, cursor_key = token_source(SALT_BYTES), token_source(SALT_BYTES)
        try:
            _write_exclusive(path, key, cursor_key)
        except FileExistsError:  # another process created it between our read and create
            key, cursor_key = _read(path)
        return cls(key, path, cursor_key)

    @property
    def salt_id(self) -> str:
        """A public identifier of this salt (not reversible): stored in the store's meta to detect a salt mismatch."""
        return id_for(self._key)

    def hash(self, value: str) -> str:
        return self._hmac(self._key, value)

    def pending_hash(self, value: str) -> str:
        """5.2 DF-A: the hash the prepared (not yet committed) salt gives `value`, as hash() will after the swap. Raises
        RuntimeError when no rotation is prepared."""
        if self._pending is None:
            raise RuntimeError("no rotation was prepared")
        return self._hmac(self._pending, value)

    def cursor_id(self, value: str) -> str:
        """An opaque id for a source file. Derived from a key that never rotates."""
        return self._hmac(self._cursor_key, value)

    @staticmethod
    def _hmac(key: bytes, value: str) -> str:
        return PREFIX + hmac.new(key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:DIGEST_CHARS]

    # --- rotation (see the module docstring) -----------------------------------------------------------------------------
    def _pending_path(self) -> Path | None:
        return None if self.path is None else self.path.with_name(self.path.name + PENDING_SUFFIX)

    def prepare_rotation(self, *, token_source=secrets.token_bytes) -> str:
        """Write the new salt next to the old one (not yet in force). Returns the new salt id."""
        self._pending = token_source(SALT_BYTES)
        pending = self._pending_path()
        if pending is not None:
            pending.unlink(missing_ok=True)
            _write_exclusive(pending, self._pending, self._cursor_key)
        return id_for(self._pending)

    def commit_rotation(self) -> None:
        """Put the prepared salt in force: an atomic replace of the file, then the in-memory key."""
        if self._pending is None:
            raise RuntimeError("no rotation was prepared")
        pending = self._pending_path()
        if pending is not None:
            os.replace(pending, self.path)
        self._key, self._pending = self._pending, None

    def abort_rotation(self) -> None:
        self._pending = None
        pending = self._pending_path()
        if pending is not None:
            pending.unlink(missing_ok=True)

    def recover(self, expected_id: str | None) -> None:
        """At start-up: finish a rotation whose database commit happened (the pending file's id is the store's), or discard
        a pending file that never made it into the store."""
        pending = self._pending_path()
        if pending is None or not pending.exists():
            return
        key, _ = _read(pending)
        if id_for(key) == expected_id:
            os.replace(pending, self.path)
            self._key = key
        else:
            pending.unlink(missing_ok=True)

    def rotate(self, *, token_source=secrets.token_bytes) -> None:
        """Replace the salt at once (no database involved: tests and the in-memory store)."""
        self.prepare_rotation(token_source=token_source)
        self.commit_rotation()
