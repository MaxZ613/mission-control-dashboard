"""Redaction: the second line of defence behind each adapter's metadata allowlist.

Strings that survive the allowlist (tool names, model names, enum-like values) are scanned for secret-shaped text. The
result is the cleaned string and the NUMBER of replacements. Nothing here ever logs, stores or returns what matched.

Matching runs on a normalised copy of the text (NFKC, invisible format characters removed) so a secret split by a
zero-width character or written with full-width letters is still found. Key-shaped rules have no leading word
boundary on purpose: "xsk-..." must still lose the "sk-..." part.
"""

import math
import re
import unicodedata
from collections import Counter

VERSION = "1"  # the ruleset version; bump when a rule changes (it is stored on every event as redaction.version)
REPLACEMENT = "[redacted]"

_MIN_HEX = 32
_HEX_ENTROPY = 3.0  # bits per character; a random hex string is near 3.7, "aaaa..." is 0
_MIN_B64 = 32
_B64_ENTROPY = 4.2  # random base64 is near 4.6 at 32+ characters; identifiers made of words stay below
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HEX_ONLY = re.compile(r"[0-9a-fA-F]+")
# The exact shapes of the ids the Anthropic API hands out (toolu_01 + 24 base62, msg_01 + 22-24, req_011C + 20...): they look
# random to the entropy rule 99% of the time, but they are identifiers, not secrets, and must stay readable and stable.
KNOWN_ID = re.compile(r"(?:srvtoolu_|toolu_|msg_vrtx_|msg_|req_)[A-Za-z0-9]{20,32}")


def entropy(text: str) -> float:
    """Shannon entropy in bits per character."""
    if not text:
        return 0.0
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in Counter(text).values())


def _hex_run(match: re.Match) -> bool:
    return entropy(match.group(0)) >= _HEX_ENTROPY


def _long_token(match: re.Match) -> bool:
    """The generic high-entropy rule: a long run of key characters that looks random rather than like words."""
    token = match.group(0)
    if _UUID.fullmatch(token) or KNOWN_ID.fullmatch(token):
        return False
    if _HEX_ONLY.fullmatch(token):
        return len(token) >= _MIN_HEX and entropy(token) >= _HEX_ENTROPY
    has_digit = any(c.isdigit() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    return len(token) >= _MIN_B64 and has_digit and has_alpha and entropy(token) >= _B64_ENTROPY


# (name, pattern, predicate or None). Order matters: block and header rules run before the key rules.
_RULES = [
    ("pem_block", re.compile(r"-----BEGIN[A-Z0-9 ]{0,40}-----[\s\S]*?(?:-----END[A-Z0-9 ]{0,40}-----|\Z)"), None),
    ("pem_header", re.compile(r"-----(?:BEGIN|END)[A-Z0-9 ]{0,40}-----"), None),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), None),
    ("openai_style", re.compile(r"sk-[A-Za-z0-9_-]{16,}"), None),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{30,}"), None),
    ("github_token", re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), None),
    ("slack_token", re.compile(r"xox[abprs]-[A-Za-z0-9-]{8,}"), None),
    ("aws_key_id", re.compile(r"(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{16}"), None),
    ("bearer", re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"), None),
    ("basic_auth", re.compile(r"(?i)basic\s+[A-Za-z0-9+/=]{8,}"), None),
    ("password_pair", re.compile(
        r"""(?i)(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|authorization)[A-Za-z_-]{0,20}["']?\s*[=:]\s*["']?[^\s"']{1,200}"""), None),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"), None),
    ("hex_run", re.compile(r"[0-9a-fA-F]{32,}"), _hex_run),  # a hex key glued to a prefix ("msg_<hex>") is still found
    ("long_token", re.compile(r"[A-Za-z0-9+/_=-]{32,}"), _long_token),
]


def normalise(text: str) -> str:
    """NFKC, then drop invisible format characters (zero-width space and joiners, bidi marks, BOM)."""
    if text.isascii():
        return text  # NFKC leaves ASCII as it is and ASCII has no format characters (fast path: whole files)
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


RULE_NAMES = tuple(name for name, _pattern, _predicate in _RULES)


def scan(text: str, names=None, accept=None) -> tuple[str, dict[str, int]]:
    """The one rule loop: (cleaned text, replacements per rule name). `names` keeps only those rules (all by default);
    `accept` maps a rule name to an extra test a match must also pass to count (the public export's scan narrows a rule
    for source code this way: public-export fix round 2). Never returns what matched."""
    clean = normalise(text)
    counts: dict[str, int] = {}
    for name, pattern, predicate in _RULES:
        if names is not None and name not in names:
            continue
        extra = (accept or {}).get(name)

        def replace(match: re.Match, name=name, predicate=predicate, extra=extra) -> str:
            if predicate is not None and not predicate(match):
                return match.group(0)
            if extra is not None and not extra(match):
                return match.group(0)
            counts[name] = counts.get(name, 0) + 1
            return REPLACEMENT

        clean = pattern.sub(replace, clean)
    return clean, counts


def redact(text: str) -> tuple[str, int]:
    """Return (cleaned text, number of replacements). Pure and total: never raises on a str."""
    clean, counts = scan(text)
    return clean, sum(counts.values())


def contains_secret(text: str) -> bool:
    return redact(text)[1] > 0
