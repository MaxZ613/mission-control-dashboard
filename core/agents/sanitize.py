"""Turns raw values from an agent's records into schema-valid metadata, or into "other".

Adapters call these before building an event; the schema validator then enforces the same rules strictly. A value that is
not the right type, is too long, matches no allowed pattern, or contains something secret-shaped never reaches the store
as given: M strings become "other" (counted), identifiers are reduced to a salted hash, identifying values (cwd, branch)
are always hashed. Counters hold numbers only.
"""

import math
from collections import Counter

from .redact import redact
from .salt import Salt
from .schema import MAX_COUNT, OTHER

MAX_RAW_LEN = 256  # anything longer than this is not a metadata string, whatever it says


class Sanitizer:
    def __init__(self, salt: Salt):
        self.salt = salt
        self.other = 0  # values stored as "other" or dropped to null because they were not metadata-shaped
        # the same, per SCHEMA field name (a constant passed by the adapter, never a name read from the data): the next
        # vendor drift is diagnosable from the counts alone
        self.other_by_field: Counter = Counter()
        self.hits = 0  # redaction rule matches, over the whole run
        self.invalid_numbers = 0

    def _clean(self, value) -> str | None:
        """The value if it is a short string with no secret-shaped text in it, else None (counted by the caller)."""
        if not isinstance(value, str) or not value or len(value) > MAX_RAW_LEN:
            return None
        _, n = redact(value)
        self.hits += n
        return None if n else value

    def count_other(self, field: str | None) -> None:
        self.other += 1
        self.other_by_field[field or "unlabelled"] += 1

    def enum(self, value, allowed, field: str | None = None) -> str | None:
        if value is None:
            return None
        if isinstance(value, str) and value in allowed:
            return value
        self.count_other(field)
        return OTHER if OTHER in allowed else None

    def text(self, value, pattern, field: str | None = None) -> str | None:
        """A constrained M string: matches its pattern and holds no secret-shaped text, else "other"."""
        if value is None:
            return None
        clean = self._clean(value)
        if clean is not None and pattern.fullmatch(clean):
            return clean
        self.count_other(field)
        return OTHER if pattern.fullmatch(OTHER) else None

    def ident(self, value, pattern, field: str | None = None) -> str | None:
        """An opaque id (message.id, tool_use_id, record uuid): kept if it fits and is clean, else reduced to a hash,
        so ids that link records together still link (the same input always gives the same output)."""
        if value is None or (isinstance(value, str) and not value):
            return None
        if not isinstance(value, str) or len(value) > 4096:
            self.count_other(field)
            return None
        clean = self._clean(value) if len(value) <= MAX_RAW_LEN else None
        if clean is not None and pattern.fullmatch(clean):
            return clean
        self.count_other(field)
        return self.salt.hash(value)

    def key(self, value, pattern, field: str | None = None) -> tuple[str | None, str | None]:
        """(raw key, stored id) for an id that also identifies an event. The raw value goes ONLY into the UUIDv5 event id (so
        the id never depends on the salt or the redaction rules) and is never stored; the stored form is ident()'s."""
        reduced = self.ident(value, pattern, field)
        raw = value if isinstance(value, str) and value and len(value) <= 4096 and "\x1f" not in value else None
        return (raw, reduced) if raw is not None else (None, None)

    def name_or_hash(self, value, allowed, field: str | None = None) -> str | None:
        """A name from a closed list stays readable; any other name (a user-defined tool, agent type, MCP server) is stored
        as its salted hash, so it still groups but says nothing."""
        if value is None:
            return None
        if isinstance(value, str) and value in allowed:
            return value
        self.count_other(field)
        return self.hashed(value)

    def hashed(self, value) -> str | None:
        """An identifying value (cwd, branch): only its salted hash is ever kept."""
        if not isinstance(value, str) or not value or len(value) > 4096:
            return None
        return self.salt.hash(value)

    def integer(self, value, lo: int = 0, hi: int = MAX_COUNT) -> int | None:
        if value is None:
            return None
        if type(value) is int and lo <= value <= hi:
            return value
        if type(value) is float and math.isfinite(value) and value == int(value) and lo <= value <= hi:
            return int(value)
        self.invalid_numbers += 1
        return None

    def flag(self, value) -> bool | None:
        if value is None:
            return None
        if type(value) is bool:
            return value
        self.invalid_numbers += 1
        return None
