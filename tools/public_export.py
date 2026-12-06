#!/usr/bin/env python
"""Public copy export (public-export step): copy an allow list of paths from one commit into a new folder outside
this repository, apply a few rewrites, scan the result, and refuse to finish if the scan finds anything.

Usage (from the repository root; the real export runs from a Terminal tab the user approves, because it looks at the
names of the folders beside the project):

    .venv\\Scripts\\python tools\\public_export.py --out C:\\path\\outside\\the\\repo\\public-copy
    .venv\\Scripts\\python tools\\public_export.py --commit stage-5-1-demo --out OUT --report scan.txt
    .venv\\Scripts\\python tools\\public_export.py --out OUT --with-v1 --markers-file C:\\outside\\words.txt
    .venv\\Scripts\\python tools\\public_export.py --scan-only OUT        (the required last step, see below)

How it works:
  * Files come from git objects only (`git ls-tree` and `git cat-file --batch` on the named commit), never from the
    working tree, so a local file that is not committed can never leak.
  * ALLOW is the one list of what may go out; NEVER and remote_tests.personal_files (the CLAUDE.md list of the user's
    own files) are checked on top of it, so a personal file inside an allowed folder still stays out.
  * The export folder is marked incomplete (MARKER) before the first file is written; the mark is removed only when
    the scan of the written folder finds nothing. A crash or a finding leaves it marked.
  * The export writes LICENSE (MIT, this year, the author from `git config user.name` at run time) and trims the
    top-level .gitignore to generic ignores.
  * The scan reads every written file (text; for a binary its Latin-1 and UTF-16 readings and a PNG's compressed text
    chunks) and every file name, plain and NFKC-normalised. Personal markers are worked out at run time (git config
    user.name and user.email, every past author, the GitHub login from the origin remote and a noreply address, the
    Windows user name, the profile folder, the computer name, the spare PC's host alias and account from
    tools/remote_tests.py, sibling folder names of the main checkout's parent, plus words from --markers-file or
    --markers-stdin) and are never written into a file or printed. Secret-shaped text is found with
    core/agents/redact.py's rules (one contract). Output is counts per rule and file names only, never the matched
    text. The author's name is allowed in README.md and LICENSE only (NAME_ALLOWANCE_FILES); two reviewed UI phrases are
exempt from the name rules everywhere (NAME_PHRASE_EXEMPT).

**Required last step:** after any hand edit of the export folder (the README, the curated docs), run
`--scan-only <folder>` again, before the first commit and before every push. It exits 0 only when the folder is clean
and holds no EXPORT-INCOMPLETE.txt. A top-level .git folder (the public repository's own) is read through git: every
blob any commit reaches and every commit message are scanned too (a push sends them all), and every commit's author and
committer address must be exactly the GitHub noreply address the plan uses (worked out like the markers: a noreply
address in the private words file, else git config user.email or a past author's; never from the command line).

Rewrites (the spare PC's runner root, host alias and account become placeholders) touch only REWRITE_FILES; the same
words anywhere else are left for the scan to block. File names in the summary are shown with any private word, home
path or key in them withheld.

Exit status: 0 the export (or scanned folder) is clean, 1 the scan found something or the folder is marked incomplete,
2 refused (bad --out, --report or --markers-file, unknown commit, two files differing only in letter case, a file name
Windows would change, no git user name), 3 git, a file write or anything else failed (one plain line, no traceback).
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import functools
import importlib.util
import os
import re
import subprocess
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

REPO = Path(__file__).resolve().parent.parent
MARKER = "EXPORT-INCOMPLETE.txt"
EXIT_OK, EXIT_FOUND, EXIT_REFUSED, EXIT_GIT = 0, 1, 2, 3
RUN = subprocess.run  # every child process goes through this (tests put the children helper here)


def _load(alias: str, relpath: str):
    spec = importlib.util.spec_from_file_location(alias, REPO / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The secret rules are core/agents/redact.py's (one contract, public-export fix round 2): reuse, never a copy here.
REDACT = _load("_pex_redact", "core/agents/redact.py")

# ------------------------------------------------------------------------------------------------- what goes out
# The one allow list: a path is exported only if it equals an entry or sits under an entry ending in "/".
ALLOW = (
    "server.py", "core/", "frontend/", "tools/", "tests/", "loop-template/", "pipeline-templates/",
    "requirements.txt", "pytest.ini", ".coveragerc", ".gitignore", ".gitattributes",
    "docs/public/",  # the curated docs, written by hand later; copied only if the commit has them
)
V1 = ("main.py", "modules/", "theme.py", "requirements-v1.txt")  # --with-v1: the Tkinter app it replaced
# Never, even inside an allowed folder (checked on top of remote_tests.personal_files). The scan checks the written
# folder against the same rules (the second guard).
NEVER_DIRS = ("docs/briefs", ".mc", ".claude", "data/private", "node_modules", "tools/spikes")
NEVER_NAME_RX = re.compile(
    r"(journal|lessons|settings|layouts?|deadlines?(_archive)?)\.(md|txt|json|jsonl|ya?ml|toml)$"
    r"|\.tsafe(-|$)|\.(key|pem|p12|pfx|db|sqlite3?|ics|har)$|-(wal|shm)$|(^|/)\.env(\.|$)"
    r"|(^|/)id_(rsa|ed25519|ecdsa)|^\.(npmrc|netrc|pypirc)$|^credentials[^/]*\.json$"
    r"|\.tsbuildinfo$",  # a TypeScript build artefact (it lists this PC's file paths)
    re.IGNORECASE)


def listed(path: str, with_v1: bool) -> bool:
    """On the allow list (before the never rules)."""
    entries = ALLOW + (V1 if with_v1 else ())
    return any(path == e or (e.endswith("/") and path.startswith(e)) for e in entries)


def allowed(path: str, with_v1: bool) -> bool:
    return listed(path, with_v1) and not never(path)


def never(path: str) -> bool:
    low = path.lower()
    if any(("/" + d + "/") in ("/" + low) for d in NEVER_DIRS):
        return True
    if NEVER_NAME_RX.search(PurePosixPath(path).name):
        return True
    return bool(_personal_files([path]))


def bad_name(path: str) -> bool:
    """A name Windows would change or misread: a part ending in a dot or a space, or holding a colon (a stream) or a
    backslash (a folder)."""
    return any(p.endswith((".", " ")) or ":" in p or "\\" in p for p in PurePosixPath(path).parts)


@functools.lru_cache(maxsize=1)
def _remote_tests():
    """tools/remote_tests.py holds the list of the user's own files and the spare PC's defaults: read them there, one
    contract for each, instead of a second copy here."""
    return _load("_pex_remote_tests", "tools/remote_tests.py")


def _personal_files(names: list[str]) -> list[str]:
    return _remote_tests().personal_files(names)


# ------------------------------------------------------------------------------------------------------ markers
@dataclass
class Markers:
    """The private words the scan blocks on. Built at run time; tests pass made-up ones."""
    name: str = ""
    email: str = ""
    user: str = ""
    computer: str = ""
    spare_host: str = ""
    spare_account: str = ""
    projects: list[str] = field(default_factory=list)  # sibling folder names of the main checkout's parent
    parent: str = ""  # the main checkout's parent folder name
    extra: list[str] = field(default_factory=list)  # --markers-file, --markers-stdin
    home: str = ""  # the profile folder's name (can differ from USERNAME)
    history: list[tuple[str, str]] = field(default_factory=list)  # (name, email) of the commit's authors, committers
    github: list[str] = field(default_factory=list)  # the GitHub login(s): origin's owner, a noreply address's login
    noreply: str = ""  # the one GitHub noreply address the public repository's commits must carry (expected_noreply)


def git(repo: Path, args: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    return RUN(["git", "-C", str(repo), *args], input=input_bytes, capture_output=True, env=env, timeout=120)


def main_checkout(repo: Path) -> Path:
    """The main checkout (a linked worktree's common dir is the main checkout's .git)."""
    done = git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    common = Path((done.stdout or b"").decode().strip()) if done.returncode == 0 else None
    return common.parent if common is not None and common.name == ".git" else repo


def spare_pc() -> tuple[str, str]:
    """The spare PC's host alias and its account (the folder after Users in the runner's default root)."""
    rt = _remote_tests()
    parts = re.split(r"[\\/]+", rt.DEFAULT_ROOT)
    account = parts[parts.index("Users") + 1] if "Users" in parts[:-1] else ""
    return rt.DEFAULT_HOST, account


BOT_DOMAINS = ("@anthropic.com",)  # a co-author line's bot address names no person


def history(repo: Path, commit: str) -> list[tuple[str, str]]:
    """Every distinct author and committer up to the commit (a past name or address is as private as today's)."""
    if commit.startswith("-"):
        return []
    done = git(repo, ["log", "--format=%an%x09%ae%n%cn%x09%ce", commit, "--"])
    pairs = set()
    for line in (done.stdout or b"").decode("utf-8", "replace").splitlines() if done.returncode == 0 else []:
        name, _, email = line.partition("\t")
        if not email.lower().endswith(BOT_DOMAINS):
            pairs.add((name.strip(), email.strip()))
    return sorted(pairs)


# A GitHub address names its account: https://[login[:token]@]github.com/<owner>/..., git@github.com:<owner>/...
GITHUB_URL_RX = re.compile(r"(?:(?P<user>[^@/:\s]+)(?::[^@/\s]*)?@)?github\.com[:/]+(?P<owner>[A-Za-z0-9-]+)", re.I)
# A GitHub noreply address ("<id>+<login>@users.noreply..." or the older "<login>@users.noreply..."): any of them
# blocks in the scan, and the user's own gives their login.
# (The lookbehind lets a match start only at the start of a word: without it a long letter run is rescanned from each
# letter, quadratic in its length.)
NOREPLY_RX = re.compile(r"(?<![A-Za-z0-9+-])(?:\d+\+)?(?P<login>[A-Za-z0-9-]+)@users\.noreply\.github\.com", re.I)


def _out(done: subprocess.CompletedProcess) -> str:
    return (done.stdout or b"").decode("utf-8", "replace").strip() if done.returncode == 0 else ""


def github_logins(repo: Path, emails: list[str]) -> list[str]:
    """Every remote's GitHub account (and a login written before @github.com), and the login of any noreply address
    among the user's and past authors' addresses."""
    found = set()
    for remote in _out(git(repo, ["remote"])).split():
        hit = GITHUB_URL_RX.search(_out(git(repo, ["remote", "get-url", remote])))
        if hit:
            found |= {g for g in (hit.group("user"), hit.group("owner")) if g and g.lower() != "git"}
    for email in emails:
        own = NOREPLY_RX.fullmatch(email.strip())
        if own:
            found.add(own.group("login"))
    return sorted(found)


def expected_noreply(emails: list[str], extra: list[str]) -> str:
    """The GitHub noreply address the plan authors the public repository with: a noreply address among the private
    words (--markers-file, --markers-stdin) if there is one, else among git config user.email and the past authors'
    addresses. Exactly one distinct address, or "" (none, or more than one: the commit-identity check then blocks)."""
    for source in (extra, emails):
        found = {e.strip() for e in source if NOREPLY_RX.fullmatch(e.strip())}
        if found:
            return found.pop() if len(found) == 1 else ""
    return ""


def derive_markers(repo: Path, env=None, extra: list[str] | None = None, commit: str = "HEAD",
                   home: Path | None = None) -> Markers:
    env = os.environ if env is None else env

    def config(key: str) -> str:
        done = git(repo, ["config", "--get", key])
        return (done.stdout or b"").decode("utf-8", "replace").strip() if done.returncode == 0 else ""

    root = main_checkout(repo)
    parent = root.parent
    try:  # worked out here and kept in memory: the names are never printed or written (counts only)
        projects = sorted(p.name for p in parent.iterdir() if p.is_dir() and p.name != root.name)
    except OSError:
        projects = []
    host, account = spare_pc()
    email = config("user.email")
    past = history(repo, commit)
    extra = list(extra or [])
    return Markers(name=config("user.name"), email=email, user=env.get("USERNAME", ""),
                   computer=env.get("COMPUTERNAME", ""), spare_host=host, spare_account=account,
                   projects=projects, parent=parent.name, extra=extra,
                   home=(Path.home() if home is None else home).name, history=past,
                   github=github_logins(repo, [email] + [e for _, e in past]),
                   noreply=expected_noreply([email] + [e for _, e in past], extra))


# ----------------------------------------------------------------------------------------------------- rewrites
@dataclass
class Rewrite:
    label: str
    rx: re.Pattern
    new: str


# Rewrites touch only these files (the runner and its tests); a spare-PC word anywhere else is left for the scan to
# block, so a rewrite can never quietly change unrelated code.
REWRITE_FILES = re.compile(r"tools/remote_tests\.py|tests/test_remote_tests[^/]*\.py")


def rewrites(markers: Markers) -> list[Rewrite]:
    """The small rewrite table: the spare PC's runner root, account and host alias become placeholders."""
    table = []
    if markers.spare_account:
        acct = re.escape(markers.spare_account)
        # <drive>:\Users\<account>\x (any slash style, doubled backslashes too) -> <drive>:\x
        table.append(Rewrite("spare PC root", re.compile(r"([A-Za-z]:)(\\\\|\\|/)Users\2" + acct + r"\2", re.I),
                             r"\1\2"))
    if markers.spare_host:
        table.append(Rewrite("spare PC host", _word(markers.spare_host), "spare-pc"))
    if markers.spare_account:
        table.append(Rewrite("spare PC account", _word(markers.spare_account), "runner"))
    return [rw for rw in table if rw.rx is not None]


def apply_rewrites(path: str, data: bytes, table: list[Rewrite], counts: dict[str, int]) -> bytes:
    if not REWRITE_FILES.fullmatch(path):
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data  # a binary is never rewritten (the scan still reads it)
    for rw in table:
        text, n = rw.rx.subn(rw.new, text)
        if n:
            counts[rw.label] = counts.get(rw.label, 0) + n
    return text.encode("utf-8")


# The exported top-level .gitignore keeps only these generic lines (reviewed, fix round 2); every other line (a
# personal file's name, another program's folder) and every comment is dropped, so nothing unknown can name anything.
GITIGNORE_KEEP = frozenset({
    "*key*.json", "*token*.json", "*credentials*.json", "*.pem", "*.p12", "*.key", ".env*", "!*.example.json",
    "*.log", "__pycache__/", "*.py[cod]", "*$py.class", ".venv/", "venv/", "env/", "ENV/", "build/", "dist/",
    "*.egg-info/", ".idea/", ".vscode/", "*.swp", "*.swo", "*~", ".DS_Store", "Thumbs.db", "desktop.ini",
    ".coverage", "*.tsafe-*", ".mc/", ".claude/", "node_modules/",
})


# Security review of the copy (2026-12-06): the files the app itself writes into its folder for whoever runs it (no
# person's name in any of them), plus key files, are ignored in the copy whether or not the private .gitignore has the
# exact line, so a clone's `git add .` never commits its user's own deadlines, settings or keys.
GITIGNORE_ALWAYS = (
    "deadlines.txt", "deadlines.txt.bak", ".deadlines-*.tmp", ".deadlines-bak-*.tmp", "deadlines_archive.txt",
    "dashboard-settings.json", "dashboard-settings.json.*.tmp", "dashboard-layouts.json", "dashboard-layouts.json.*.tmp",
    "!deadlines.example.txt", "*.key", "node_modules/",
)


def trim_gitignore(data: bytes, counts: dict[str, int]) -> bytes:
    lines = [line.strip() for line in data.decode("utf-8", "replace").splitlines()]
    keep = GITIGNORE_KEEP | frozenset(GITIGNORE_ALWAYS)
    kept = [line for line in lines if line in keep]
    kept += [line for line in GITIGNORE_ALWAYS if line not in kept]
    dropped = sum(1 for line in lines if line and not line.startswith("#") and line not in keep)
    if dropped:
        counts["gitignore lines dropped"] = counts.get("gitignore lines dropped", 0) + dropped
    return ("# Generic ignores (the public export keeps only these)\n" + "".join(f"{line}\n" for line in kept)).encode()


LICENSE_TEXT = """MIT License

Copyright (c) {year} {name}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def license_text(name: str, year: int | None = None) -> str:
    """MIT (the user's decision, 2026-12-05); the name is git config user.name at run time, never written in code."""
    return LICENSE_TEXT.format(year=year or datetime.date.today().year, name=name.strip())


# --------------------------------------------------------------------------------------------------------- scan
PUTTY_RX = re.compile(r"PuTTY-" r"User-Key-File")  # the one key header redact.py has no rule for
# Case-sensitive for the Unix forms, so an API's "/users/" is not a home folder; any case for drive paths. The
# account after the home folder is captured: every account blocks except NEUTRAL_ACCOUNT.
# (Written in pieces so this file does not hold a home path shape itself: the export scans its own tools too.)
_SEPS = r"[\\/]+"  # one class: overlapping alternatives backtrack exponentially on a run of slashes
HOME_HEADS = (r"[A-Za-z]:" + _SEPS + r"(?i:users|documents and settings)" + _SEPS,  # a drive path, any case
              r"/(?i:[a-z]/users)/",  # git-bash and WSL
              "/" + "home/", "/" + "Users/")  # Unix and macOS: case-sensitive
HOME_RX = re.compile("(?:" + "|".join(HOME_HEADS) + r")(?P<acct>[^\\/\s\"'`<>|*?]*)")
# The one made-up account the tests use in home paths (public-export fix round, the planner's decision): a path under
# it is test data, not anyone's home. Matched without regard to case (tests check case folding with it).
NEUTRAL_ACCOUNT = "someone"
# Sibling folder names the scan does not block on (reviewed, public-export fix round). Shell-style patterns, any case.
SIBLING_SKIP = (
    "test",  # an ordinary word: it is in most test file names, so as a marker it blocks nothing private
    "mc-loop-*",  # this project's own loop repos: code and tests name them by convention (CLAUDE.md, loop rules)
    "mc-desk",  # this project's own desk repo, named in code the same way
    # Fix round 4 (the planner checked the neighbouring names, names only, with the user's approval): the only three
    # that occur in exported code, each harmless there.
    "AppData",  # the standard Windows profile folder name; a neighbouring folder happens to share it
    "Dashboard Project",  # this project's own folder name, used in made-up paths in tests
    "mc-demo",  # a coincidence: part of a uuid namespace string in tools/demo_timeline.py
)
# redact.py's rules the scan leaves out, each with its reason; every other rule of redact.py blocks.
SECRET_RULES_SKIPPED = {
    "basic_auth": "'basic' and a long word is ordinary English in comments and docs",
    "pem_block": "pem_header finds the same block by its lines",
}
SCAN_SECRET_RULES = tuple(n for n in REDACT.RULE_NAMES if n not in SECRET_RULES_SKIPPED)
_PAIR_VALUE = re.compile(r"[=:]\s*[\"'](?P<value>[^\s\"']*)")  # in code: a quoted literal only
_PAIR_VALUE_LOOSE = re.compile(r"[=:]\s*[\"']?(?P<value>[^\s\"']*)")  # in config and docs: quoted or not
_PLACEHOLDER = set("<>{}[]$%()\\")
# Files that are config, docs or scripts, not code: a password pair there counts unquoted too (`API_KEY=...`).
LOOSE_PAIR_SUFFIXES = (".md", ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".sh", ".ps1", ".bat",
                       ".cmd", ".env", ".properties")


def _secret_value(value: str) -> bool:
    """8 or more characters with a letter and a digit, no placeholder characters, and a slash only as base64 has it
    (not a URL, not a path that starts with / or ., not a file name with a dot)."""
    if "/" in value and ("://" in value or value.startswith(("/", ".")) or "." in value):
        return False
    return (len(value) >= 8 and any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
            and not set(value) & _PLACEHOLDER)


def _secret_pair(match: re.Match) -> bool:
    """redact.py's password_pair, narrowed for source code: `token = make_token()` and `TOKEN_FILE = "upload-token"`
    are code, so in code a pair counts only when its value is a quoted literal that looks like a secret."""
    found = _PAIR_VALUE.search(match.group(0))
    return found is not None and _secret_value(found.group("value"))


def _secret_pair_loose(match: re.Match) -> bool:
    found = _PAIR_VALUE_LOOSE.search(match.group(0))
    return found is not None and _secret_value(found.group("value"))


# Addresses that name nobody: the reserved example domains, the co-author bot, GitHub noreply (its own rule).
RESERVED_DOMAINS = ("example.com", "example.org", "example.net", "localhost", "anthropic.com",
                    "users.noreply.github.com")
RESERVED_ADDRESSES = ("git@github.com",)  # GitHub's ssh address, in every ssh clone URL
RESERVED_SUFFIXES = (".example", ".invalid", ".test", ".localhost", ".example.com", ".example.org", ".example.net")


def _foreign_email(match: re.Match) -> bool:
    """redact.py's email rule: any address blocks (someone else's is as private as the user's) except reserved ones."""
    if match.group(0).lower() in RESERVED_ADDRESSES:
        return False
    domain = match.group(0).rsplit("@", 1)[-1].lower()
    return not (domain in RESERVED_DOMAINS or domain.endswith(RESERVED_SUFFIXES))


SECRET_ACCEPT = {"password_pair": _secret_pair, "email": _foreign_email}
SECRET_ACCEPT_LOOSE = {"password_pair": _secret_pair_loose, "email": _foreign_email}
_ICONS = "frontend/src-tauri/icons/"
# Reviewed test vectors: path -> the redact.py rules that file may hold. Never a marker, home path or key header.
SECRET_EXEMPT = {
    "frontend/src-tauri/src/signing_vectors.json": ("hex_run", "long_token"),  # the signing parity test vectors
    "frontend/pnpm-lock.yaml": ("long_token",),  # sha512 integrity values of public packages
    "frontend/src-tauri/Cargo.lock": ("hex_run", "long_token"),  # sha256 checksums of public crates (hex: both)
    # Fix round 4 (one entry per file and rule; tests/test_public_export.py pins this exact list). A hex value
    # matches both hex rules (hex_run, and long_token's hex branch), so a file of hashes lists both.
    "tests/presence_vectors.json": ("hex_run", "long_token"),  # presence test vectors: made-up keys, hashes, signatures
    "frontend/src/security/demoPresenceKey.ts": ("hex_run", "long_token"),  # the demo presence key, public on purpose
    "frontend/src/loops/__fixtures__/lineage.json": ("hex_run", "long_token"),  # made-up commit, tree, pin hashes
    "frontend/src/loops/__fixtures__/loops.json": ("hex_run", "long_token"),  # made-up commit hashes
    "frontend/src/loops/__fixtures__/realistic.json": ("hex_run", "long_token"),  # made-up commit hashes
    "frontend/src/timeline/__fixtures__/realistic.json": ("hex_run", "long_token"),  # made-up run ids and hashes
    "tests/fixtures/bbc_world.xml": ("long_token",),  # a recorded public news feed: long article URL paths
    "frontend/src-tauri/Cargo.toml": ("long_token",),  # a Windows crate feature name (Win32_System_...)
    "frontend/src-tauri/tauri.conf.json": ("email",),  # its icon list names the @2x icon below (an address shape)
    _ICONS + "128x128" "@2x.png": ("email",),  # Tauri's icon name is address-shaped (written in two pieces here)
    # Tauri's standard Store logo names: the path itself reads as a long token; the images hold no text chunks.
    **{_ICONS + f"Square{n}x{n}Logo.png": ("long_token",) for n in (30, 71, 89, 107, 142, 150, 284, 310)},
}
# The author's name (git config user.name, all its forms) is allowed in these files only (the user, 2026-12-05).
NAME_ALLOWANCE_FILES = ("README.md", "LICENSE")
# Ordinary UI phrases the 3-letter capitalised-name rule would block (the user decided this on 2026-12-05, public
# export fix round 3). Exact, case-sensitive, on word boundaries; blanked only for the name rules (NAME_RULES), in
# every file, through the same allowance as NAME_ALLOWANCE_FILES. Anything else holding the word still blocks. The
# whole phrase is blanked, so this list assumes no name part is "turns" or "items" (reviewed).
NAME_PHRASE_EXEMPT = ("Max turns", "Max items")
NAME_PHRASE_RX = tuple(re.compile(r"(?<![A-Za-z0-9])" + re.escape(p) + r"(?![A-Za-z0-9])") for p in NAME_PHRASE_EXEMPT)
BIG_BINARY = 1_000_000
# JSON is code's config or a test fixture; any other JSON is treated as data that may be someone's.
JSON_FIXTURE_DIRS = ("tests/", "loop-template/", "pipeline-templates/")
JSON_FIXTURE_PART = ("/__fixtures__/",)
JSON_CONFIG = ("frontend/package.json", "frontend/tsconfig.json", "frontend/src-tauri/tauri.conf.json",
               "frontend/src-tauri/capabilities/default.json", "frontend/src-tauri/src/signing_vectors.json",
               "core/agents/prices.json")
RULES = ("name", "email", "history", "history-email", "github-login", "windows-user", "computer-name", "spare-pc", "other-project",
         "parent-folder", "marker", "home-path", *("secret:" + n for n in SCAN_SECRET_RULES), "secret:putty_key",
         "never-list", "personal-file", "json-data", "large-binary", "commit-identity")


OPEN_END = 5  # a marker this long also blocks with anything after it (a user name with digits, "<name>Desk")


def _word(value: str, open_end: bool = False) -> re.Pattern | None:
    value = value.strip()
    if len(value) < 3:
        return None  # too short to tell from ordinary text
    tail = "" if open_end and len(value) >= OPEN_END else r"(?![A-Za-z0-9])"
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(value) + tail, re.I)


def _marker(value: str) -> re.Pattern | None:
    return _word(value, open_end=True)


def _capitalised(value: str) -> re.Pattern:
    """A three-letter name part as a capitalised whole word only ("Ann", not "ann" or "annual"): short enough to be
    ordinary text in lower case."""
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(value[:1].upper() + value[1:].lower()) + r"(?![A-Za-z0-9])")


def _name(value: str) -> list[re.Pattern]:
    """A full name in either order with any separator between its parts (space, dot, dash, underscore, or none),
    each part of 4 or more letters on its own, and a 3-letter part as a capitalised word."""
    words = [p for p in value.split() if p]
    parts = [re.escape(p) for p in words]
    if not parts or len("".join(parts)) < 3:
        return []
    if len(words) == 1 and len(words[0]) == 3:
        return [_capitalised(words[0])]  # a one-word name this short is matched like a short name part
    sep = r"[ ._-]?"
    found = [re.compile(r"(?<![A-Za-z0-9])(" + sep.join(parts) + "|" + sep.join(reversed(parts)) + r")(?![A-Za-z0-9])",
                        re.I)]
    if len(parts) > 1:
        found += [_word(p) for p in words if len(p) >= 4]
        found += [_capitalised(p) for p in words if len(p) == 3]
    return found


def _email(value: str) -> list[re.Pattern | None]:
    local = value.split("@")[0] if "@" in value else ""
    return [_word(value), _marker(local) if len(local) >= 4 else None]


def marker_rules(m: Markers) -> list[tuple[str, re.Pattern]]:
    rules: list[tuple[str, re.Pattern | None]] = [("name", rx) for rx in _name(m.name)]
    rules += [("email", rx) for rx in _email(m.email)]
    rules += [("github-login", _marker(login)) for login in m.github]
    rules += [("windows-user", _marker(m.user)), ("windows-user", _marker(m.home)),
              ("computer-name", _marker(m.computer)),
              ("spare-pc", _marker(m.spare_host)), ("spare-pc", _marker(m.spare_account)),
              ("parent-folder", _word(m.parent))]
    for name, email in m.history:
        rules += [("history", rx) for rx in _name(name)] + [("history-email", rx) for rx in _email(email)]
    rules += [("other-project", _word(p)) for p in m.projects if len(p) >= 4 and not sibling_skipped(p)]
    rules += [("marker", _marker(x)) for x in m.extra]
    return [(rule, rx) for rule, rx in rules if rx is not None]


def name_allowance(m: Markers) -> list[re.Pattern]:
    """The author's name in every form the name rule knows, blanked in NAME_ALLOWANCE_FILES before they are scanned."""
    return _name(m.name)


def sibling_skipped(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name.casefold(), pattern.casefold()) for pattern in SIBLING_SKIP)


def sibling_counts(m: Markers) -> tuple[int, int]:
    """(sibling folder names the scan blocks on, names on the reviewed skip list): counts only, never the names."""
    long_enough = [p for p in m.projects if len(p) >= 4]
    skipped = sum(1 for p in long_enough if sibling_skipped(p))
    return len(long_enough) - skipped, skipped


def home_hits(subject: str) -> int:
    return sum(1 for m in HOME_RX.finditer(subject) if m.group("acct").casefold() != NEUTRAL_ACCOUNT)


def json_data(path: str) -> bool:
    if not path.lower().endswith((".json", ".jsonl")):
        return False
    if path.startswith(JSON_FIXTURE_DIRS) or any(p in "/" + path for p in JSON_FIXTURE_PART):
        return False
    return path not in JSON_CONFIG


def is_binary(data: bytes) -> bool:
    if b"\0" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
INFLATE_LIMIT = 10_000_000  # a compressed text chunk is read up to this size (no decompression bomb)


def _inflate(raw: bytes) -> bytes:
    try:
        return zlib.decompressobj().decompress(raw, INFLATE_LIMIT)
    except zlib.error:
        return b""


def png_texts(data: bytes) -> list[str]:
    """A PNG's compressed text chunks (zTXt, and iTXt with its compression flag), inflated: the Latin-1 reading only
    sees the uncompressed ones."""
    if not data.startswith(PNG_SIGNATURE):
        return []
    found, pos = [], len(PNG_SIGNATURE)
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        if kind == b"zTXt":
            key, _, rest = body.partition(b"\0")
            found.append(key.decode("latin-1") + " " + _inflate(rest[1:]).decode("latin-1"))
        elif kind == b"iTXt":
            key, _, rest = body.partition(b"\0")
            compressed, rest = rest[:1] == b"\x01", rest[2:]
            _lang, _, rest = rest.partition(b"\0")
            _tkey, _, text = rest.partition(b"\0")
            found.append(key.decode("latin-1") + " " + (_inflate(text) if compressed else text).decode("utf-8", "replace"))
        pos += 12 + length
    return found


def readings(data: bytes) -> list[str]:
    """The ways a file's bytes can hold text: UTF-8 for a text file; for a binary its Latin-1 runs (paths in image
    metadata), UTF-16 in both byte orders and both alignments (a PowerShell-written file, a resource string), and a
    PNG's compressed text chunks."""
    if not is_binary(data):
        return [data.decode("utf-8")]
    found = [data.decode("latin-1")]
    for start in (0, 1):
        for codec in ("utf-16-le", "utf-16-be"):
            chunk = data[start:]
            found.append(chunk[:len(chunk) // 2 * 2].decode(codec, "ignore"))
    return found + png_texts(data)


_EMAIL_WORD_SPLIT = re.compile(r"[\s\"'<>(),;:\[\]`=]+")
NAME_RULES = ("name", "history")  # the rules the author's-name allowance may blank (never an address or login)


def _hits(subject: str, mrules: list[tuple[str, re.Pattern]], exempt: tuple[str, ...] = (),
          accept: dict | None = None, structural: bool = True) -> dict[str, int]:
    got: dict[str, int] = {}
    extra = [("github-login", NOREPLY_RX), ("secret:putty_key", PUTTY_RX)] if structural else []
    for rule, rx in list(mrules) + extra:
        n = len(rx.findall(subject))
        if n:
            got[rule] = got.get(rule, 0) + n
    if not structural:
        return got
    accept = SECRET_ACCEPT if accept is None else accept
    names = [n for n in SCAN_SECRET_RULES if n not in exempt]
    _clean, secrets = REDACT.scan(subject, [n for n in names if n != "email"], accept)
    if "email" in names:
        # redact.py's email pattern rescans a long letter run from each letter (quadratic: a base64 run beside a CSS
        # "@media" took minutes), so it reads only the words holding an "@": an address never spans a space, quote,
        # bracket or separator. Changing the pattern itself would change redact.py's VERSION.
        words = " ".join(w for w in _EMAIL_WORD_SPLIT.split(subject) if "@" in w)
        if words:
            secrets.update(REDACT.scan(words, ["email"], accept)[1])
    for name, n in secrets.items():
        got["secret:" + name] = n
    n = home_hits(subject)
    if n:
        got["home-path"] = n
    return got


def _form_hits(subject: str, mrules: list[tuple[str, re.Pattern]], exempt: tuple[str, ...], accept: dict | None,
               structural: bool) -> dict[str, int]:
    """One reading, also %-decoded (a file:// URL, an encoded path) and NFKC-normalised (full-width letters, a
    zero-width character inside a word); the largest count of its forms, so a plain match is not counted twice."""
    forms = {subject}
    if "%" in subject:
        forms.add(unquote(subject))
    forms |= {REDACT.normalise(form) for form in forms}
    got: dict[str, int] = {}
    for form in forms:
        for rule, n in _hits(form, mrules, exempt, accept, structural).items():
            got[rule] = max(got.get(rule, 0), n)
    return got


def content_hits(subjects: list[str], mrules: list[tuple[str, re.Pattern]], exempt: tuple[str, ...] = (),
                 allow: list[re.Pattern] | tuple = (), accept: dict | None = None) -> dict[str, int]:
    """Hits over every reading. The name rules run on a copy with the allowed patterns blanked (`allow`: the author's
    name in NAME_ALLOWANCE_FILES; and in every file the reviewed NAME_PHRASE_RX), every other rule on the reading as
    it is: an address, login or user name that contains the name still blocks."""
    total: dict[str, int] = {}
    allow = tuple(allow) + NAME_PHRASE_RX
    names = [r for r in mrules if r[0] in NAME_RULES]
    others = [r for r in mrules if r[0] not in NAME_RULES]
    for subject in subjects:
        got = _form_hits(subject, others, exempt, accept, True)
        blanked = subject
        for rx in allow:
            blanked = rx.sub(" ", blanked)
        for rule, n in _form_hits(blanked, names, exempt, accept, False).items():
            got[rule] = got.get(rule, 0) + n
        for rule, n in got.items():
            total[rule] = total.get(rule, 0) + n
    return total


def mask(path: str, mrules: list[tuple[str, re.Pattern]]) -> str:
    """A file name as the report shows it: any private word, home path or key in it is withheld."""
    shown = unquote(path) if "%" in path else path
    for rule, rx in list(mrules) + [("github-login", NOREPLY_RX), ("home-path", HOME_RX)]:
        shown = rx.sub(f"<withheld:{rule}>", shown)
    return REDACT.scan(shown, SCAN_SECRET_RULES, SECRET_ACCEPT)[0]


def scan_file(path: str, data: bytes, mrules: list[tuple[str, re.Pattern]],
              allow: list[re.Pattern] | tuple = ()) -> dict[str, int]:
    """Counts per rule for one file (its name and its content). Never returns the matched text."""
    hits: dict[str, int] = {}

    def add(rule: str, n: int = 1) -> None:
        if n:
            hits[rule] = hits.get(rule, 0) + n

    accept = SECRET_ACCEPT_LOOSE if path.lower().endswith(LOOSE_PAIR_SUFFIXES) else SECRET_ACCEPT
    for rule, n in content_hits([path] + readings(data), mrules, SECRET_EXEMPT.get(path, ()),
                                allow if path in NAME_ALLOWANCE_FILES else (), accept).items():
        add(rule, n)
    if _personal_files([path]):
        add("personal-file")
    elif never(path):
        add("never-list")
    if json_data(path):
        add("json-data")
    if is_binary(data) and len(data) > BIG_BINARY:
        add("large-binary")
    return hits


@dataclass
class ScanResult:
    counts: dict[str, int] = field(default_factory=dict)  # rule -> matches
    files: dict[str, list[str]] = field(default_factory=dict)  # rule -> file names
    scanned: int = 0

    @property
    def clean(self) -> bool:
        return not self.counts


def scan_tree(out: Path, mrules: list[tuple[str, re.Pattern]], allow: list[re.Pattern] | tuple = ()) -> ScanResult:
    result = ScanResult()
    for file in sorted(out.rglob("*")):
        if not file.is_file():
            continue
        rel = file.relative_to(out).as_posix()
        if rel == MARKER or rel.split("/")[0] == ".git":  # the public repository's own git folder is never pushed
            continue
        result.scanned += 1
        for rule, n in scan_file(rel, file.read_bytes(), mrules, allow).items():
            result.counts[rule] = result.counts.get(rule, 0) + n
            result.files.setdefault(rule, []).append(mask(rel, mrules))
    return result


# ------------------------------------------------------------------------------------------------------- export
class Refused(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _in_repo(path: Path, repo: Path) -> bool:
    path = Path(os.path.abspath(path))
    return any(_inside(path.resolve(), root) or _inside(path, root)
               for root in {repo.resolve(), main_checkout(repo).resolve()})


def check_out(out: Path, repo: Path) -> Path:
    out = Path(os.path.abspath(out))
    resolved = out.resolve()
    for root in {repo.resolve(), main_checkout(repo).resolve()}:
        if _inside(resolved, root) or _inside(out, root):
            raise Refused(EXIT_REFUSED, "refused: --out must be outside the repository")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise Refused(EXIT_REFUSED, "refused: --out must be an empty folder or not exist yet")
    return out


def resolve_commit(repo: Path, commit: str) -> str:
    if commit.startswith("-"):
        raise Refused(EXIT_REFUSED, f"refused: {commit!r} is not a commit name")
    done = git(repo, ["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"])
    sha = (done.stdout or b"").decode().strip()
    if done.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha):
        raise Refused(EXIT_REFUSED, f"refused: {commit!r} is not a commit this checkout knows")
    return sha


def list_blobs(repo: Path, sha: str) -> list[tuple[str, str, str]]:
    """(mode, object id, path) of every file in the commit."""
    done = git(repo, ["ls-tree", "-r", "-z", "--full-tree", sha])
    if done.returncode != 0:
        raise Refused(EXIT_GIT, "git ls-tree failed")
    items = []
    for entry in (done.stdout or b"").split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        if kind == "blob":
            items.append((mode, oid, path.decode("utf-8")))
    return items


def read_blobs(repo: Path, oids: list[str]) -> list[bytes]:
    if not oids:
        return []
    done = git(repo, ["--no-replace-objects", "cat-file", "--batch"], input_bytes=("\n".join(oids) + "\n").encode())
    if done.returncode != 0:
        raise Refused(EXIT_GIT, "git cat-file failed")
    raw, pos, out = done.stdout, 0, []
    for oid in oids:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode().split()
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise Refused(EXIT_GIT, "git cat-file gave an unexpected answer")
        size = int(header[2])
        out.append(raw[nl + 1:nl + 1 + size])
        pos = nl + 1 + size + 1
    return out


@dataclass
class Outcome:
    code: int
    commit: str = ""
    exported: int = 0
    skipped_links: int = 0
    never: list[str] = field(default_factory=list)  # on the allow list but left out by the never rules
    rewrites: dict[str, int] = field(default_factory=dict)
    scan: ScanResult = field(default_factory=ScanResult)
    siblings: tuple[int, int] = (0, 0)  # (sibling names blocked on, names skipped): counts only
    marked: bool = False  # --scan-only: the folder holds the incomplete mark


def mark(out: Path) -> None:
    """Written before the first file, removed only after a clean scan."""
    (out / MARKER).write_text("This export did not finish or its scan found something. Do not publish it.\n",
                              encoding="utf-8")


def export(repo: Path, commit: str, out: Path, markers: Markers, with_v1: bool = False,
           year: int | None = None) -> Outcome:
    out = check_out(out, repo)
    if not markers.name.strip():
        raise Refused(EXIT_REFUSED, "refused: git config user.name is empty (the LICENSE names the author)")
    sha = resolve_commit(repo, commit)
    blobs = list_blobs(repo, sha)
    on_list = [b for b in blobs if listed(b[2], with_v1)]
    chosen = [b for b in on_list if not never(b[2])]
    links = [b for b in chosen if b[0] in ("120000", "160000")]  # a symlink or submodule is never followed or copied
    chosen = [b for b in chosen if b not in links]
    folded = [b[2].casefold() for b in chosen]
    if len(set(folded)) != len(folded):  # Windows would write one over the other
        raise Refused(EXIT_REFUSED, "refused: two files in the commit differ only in letter case")
    if any(bad_name(b[2]) for b in chosen):
        raise Refused(EXIT_REFUSED, "refused: a file name in the commit ends in a dot or a space, or holds a colon or "
                                    "a backslash (Windows would change it)")
    mrules = marker_rules(markers)
    out.mkdir(parents=True, exist_ok=True)
    mark(out)
    outcome = Outcome(code=EXIT_FOUND, commit=sha, skipped_links=len(links),
                      never=[mask(b[2], mrules) for b in on_list if never(b[2])], siblings=sibling_counts(markers))
    table = rewrites(markers)
    for (mode, oid, path), data in zip(chosen, read_blobs(repo, [o for _, o, _ in chosen])):
        target = out.joinpath(*PurePosixPath(path).parts)
        if not _inside(target.resolve(), out.resolve()):
            raise Refused(EXIT_GIT, "refused: a path in the commit points outside the export folder")
        target.parent.mkdir(parents=True, exist_ok=True)
        data = apply_rewrites(path, data, table, outcome.rewrites)
        if path == ".gitignore":
            data = trim_gitignore(data, outcome.rewrites)
        target.write_bytes(data)
        outcome.exported += 1
    (out / "LICENSE").write_bytes(license_text(markers.name, year).encode("utf-8"))
    outcome.scan = scan_tree(out, mrules, name_allowance(markers))
    if outcome.scan.clean:
        (out / MARKER).unlink()
        outcome.code = EXIT_OK
    return outcome


HISTORY = "git history: "  # how a finding in the public repository's own history is shown


IDENTITY = "commit-identity"
# Every history read uses the objects as stored: a replace ref (refs/replace) hides an object from log and rev-list,
# and a push still sends the original (fix round 3 review).
NO_REPLACE = "--no-replace-objects"
NO_EXPECTED = (HISTORY + "no expected GitHub noreply address could be worked out (git config user.email or the "
               "private words file must hold exactly one)")


def annotated_tags(folder: Path) -> list[tuple[str, str]]:
    """(tagger address, message) of every annotated tag: a push with tags sends both."""
    done = git(folder, [NO_REPLACE, "for-each-ref", "refs/tags",
                        "--format=%(objecttype)%00%(taggeremail)%00%(contents)%01"])
    if done.returncode != 0:
        raise Refused(EXIT_GIT, "git for-each-ref failed in the scanned folder")
    found = []
    for record in (done.stdout or b"").decode("utf-8", "replace").split("\x01"):
        parts = record.lstrip("\n").split("\0")
        if len(parts) >= 3 and parts[0] == "tag":
            found.append((parts[1].strip().strip("<>"), "\0".join(parts[2:])))
    return found


def check_identity(folder: Path, expected: str, result: ScanResult) -> None:
    """Every commit's author and committer address, and every annotated tag's tagger address, must be exactly the
    expected noreply address (the plan authors the public repository with it). Each wrong commit or tag counts once;
    the report never shows an address or a name. With commits but no expected address, one plain finding. A
    repository with no commits yet passes (the last scan runs before the first commit too)."""
    done = git(folder, [NO_REPLACE, "log", "--all", "--format=%ae%x09%ce"])
    if done.returncode != 0:
        raise Refused(EXIT_GIT, "git log failed in the scanned folder")
    commits = [line.split("\t") for line in (done.stdout or b"").decode("utf-8", "replace").splitlines() if line]
    if not commits:
        return
    if not expected:
        _record(result, NO_EXPECTED, {IDENTITY: 1})
        return
    wrong = sum(1 for addresses in commits if any(a.strip() != expected for a in addresses))
    if wrong:
        _record(result, HISTORY + "a commit's author or committer address", {IDENTITY: wrong})
    wrong_tags = sum(1 for tagger, _message in annotated_tags(folder) if tagger != expected)
    if wrong_tags:
        _record(result, HISTORY + "a tag's tagger address", {IDENTITY: wrong_tags})


def scan_history(folder: Path, mrules: list[tuple[str, re.Pattern]], allow: list[re.Pattern],
                 result: ScanResult, expected: str = "") -> None:
    """The public repository's own history (a top-level .git in the folder): every blob any commit can reach, by its
    path, and every commit message. A word fixed in a later commit is still in an earlier one, and a push sends them
    all. The commits' author and committer addresses are checked against the expected noreply address
    (check_identity), not scanned for markers: by the plan they carry the user's GitHub noreply address."""
    if not (folder / ".git").exists():
        return
    check_identity(folder, expected, result)
    done = git(folder, [NO_REPLACE, "rev-list", "--objects", "--all"])
    if done.returncode != 0:
        raise Refused(EXIT_GIT, "git rev-list failed in the scanned folder")
    named = [line.split(" ", 1) for line in _out(done).splitlines() if " " in line]
    if named:
        check = git(folder, [NO_REPLACE, "cat-file", "--batch-check"], input_bytes=("\n".join(o for o, _ in named) + "\n").encode())
        kinds = dict(line.split()[:2] for line in _out(check).splitlines() if len(line.split()) >= 2)
        blobs = [(oid, path) for oid, path in named if kinds.get(oid) == "blob"]
        for (oid, path), data in zip(blobs, read_blobs(folder, [oid for oid, _ in blobs])):
            _record(result, HISTORY + mask(path, mrules), scan_file(path, data, mrules, allow))
    log = git(folder, [NO_REPLACE, "log", "--all", "--format=%B%x00"])
    for message in (log.stdout or b"").decode("utf-8", "replace").split("\0") if log.returncode == 0 else []:
        if message.strip():
            _record(result, HISTORY + "a commit message", content_hits([message], mrules))
    for _tagger, message in annotated_tags(folder):
        if message.strip():
            _record(result, HISTORY + "a tag message", content_hits([message], mrules))


def _record(result: ScanResult, shown: str, hits: dict[str, int]) -> None:
    for rule, n in hits.items():
        result.counts[rule] = result.counts.get(rule, 0) + n
        result.files.setdefault(rule, []).append(shown)


def scan_only(repo: Path, folder: Path, markers: Markers) -> Outcome:
    """--scan-only: scan a written folder again (after hand edits), and the history of its own git repository if it
    has one. Clean only with no finding and no incomplete mark."""
    folder = Path(os.path.abspath(folder))
    if not folder.is_dir():
        raise Refused(EXIT_REFUSED, "refused: --scan-only needs an existing folder")
    outcome = Outcome(code=EXIT_FOUND, siblings=sibling_counts(markers))
    mrules = marker_rules(markers)
    outcome.scan = scan_tree(folder, mrules, name_allowance(markers))
    scan_history(folder, mrules, name_allowance(markers), outcome.scan, markers.noreply)
    outcome.marked = (folder / MARKER).exists()
    if outcome.scan.clean and not outcome.marked:
        outcome.code = EXIT_OK
    return outcome


NEXT_STEP = ("before the first commit and before every push, after any hand edit: run --scan-only on the folder "
             "again")


def scan_lines(outcome: Outcome) -> list[str]:
    used, skipped = outcome.siblings
    lines = [f"sibling folder names checked: {used} ({skipped} on the reviewed skip list); never shown",
             f"scanned {outcome.scan.scanned} files"]
    if outcome.marked:
        lines.append(f"incomplete mark: present ({MARKER}); this folder must not be published")
    if outcome.scan.clean:
        lines.append("scan: clean")
    else:
        then = f"the folder stays marked incomplete ({MARKER})" if outcome.commit else "do not commit or push it"
        lines.append(f"scan: BLOCKED ({sum(outcome.scan.counts.values())} findings); {then}")
        for rule in RULES:
            if rule in outcome.scan.counts:
                files = outcome.scan.files[rule]
                lines.append(f"  {rule}: {outcome.scan.counts[rule]} in {len(files)} files")
                lines += [f"    {f}" for f in files]
    if outcome.code == EXIT_OK:
        lines.append("next: " + NEXT_STEP)
    return lines


def summary(outcome: Outcome, out: Path) -> str:
    lines = [f"commit {outcome.commit[:10]}: {outcome.exported} files exported",  # never the folder: it names a home
             f"left out by the never list inside allowed folders: {len(outcome.never)}",
             *[f"  {p}" for p in outcome.never],
             f"symlinks skipped: {outcome.skipped_links}",
             "rewrites: " + (", ".join(f"{k} {v}" for k, v in sorted(outcome.rewrites.items())) or "none"),
             *scan_lines(outcome)]
    return "\n".join(lines) + "\n"


def read_markers(args: argparse.Namespace, repo: Path) -> list[str]:
    """Extra private words, one per line, from a file outside the repository and the export folder, or from stdin:
    never the command line, which shell history and process lists keep."""
    lines: list[str] = []
    if args.markers_file is not None:
        target = args.out if args.out is not None else args.scan_only
        source = Path(os.path.abspath(args.markers_file))
        if _in_repo(source, repo) or _inside(source.resolve(), Path(os.path.abspath(target)).resolve()):
            raise Refused(EXIT_REFUSED, "refused: --markers-file must be outside the repository and the export folder")
        try:
            lines += source.read_text(encoding="utf-8-sig").splitlines()  # -sig: PowerShell writes a byte-order mark
        except OSError:
            raise Refused(EXIT_REFUSED, "refused: --markers-file cannot be read") from None
    if args.markers_stdin:  # (PowerShell 5.1 pipes non-ASCII letters as "?": use a file for such words)
        lines += sys.stdin.read().lstrip("\ufeff").splitlines()
    words = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    if any(len(word) < 3 for word in words):  # it would be dropped without a word: say so instead
        raise Refused(EXIT_REFUSED, "refused: a private word shorter than 3 characters cannot be told from ordinary "
                                    "text")
    return words


def main(argv: list[str] | None = None, repo: Path = REPO, env=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--out", type=Path, help="a new folder outside the repository")
    parser.add_argument("--scan-only", type=Path, metavar="DIR", help="scan a written export folder again, no export")
    parser.add_argument("--with-v1", action="store_true", help="include the V1 Tkinter app")
    parser.add_argument("--report", type=Path, help="also write the summary to this file (outside the folder)")
    parser.add_argument("--markers-file", type=Path, help="extra private words, one per line (outside the repository)")
    parser.add_argument("--markers-stdin", action="store_true", help="read extra private words from stdin")
    args = parser.parse_args(argv)
    if (args.out is None) == (args.scan_only is None):
        parser.error("give one of --out and --scan-only")
    try:
        folder = Path(os.path.abspath(args.out if args.out is not None else args.scan_only))
        if args.report is not None and _inside(Path(os.path.abspath(args.report)), folder):
            raise Refused(EXIT_REFUSED, "refused: --report must be outside the folder")
        markers = derive_markers(repo, env, read_markers(args, repo), args.commit)
        if args.scan_only is not None:
            outcome = scan_only(repo, folder, markers)
            text = "\n".join(scan_lines(outcome)) + "\n"
        else:
            outcome = export(repo, args.commit, folder, markers, args.with_v1)
            text = summary(outcome, folder)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return exc.code
    except OSError as exc:  # never a traceback: it would print the export folder, a home path
        print(f"export failed: {type(exc).__name__} (errno {exc.errno}); the folder stays marked incomplete",
              file=sys.stderr)
        return EXIT_GIT
    except Exception as exc:  # the same for anything else: one plain line, never the message (it may hold a path)
        print(f"export failed: {type(exc).__name__}; the folder stays marked incomplete", file=sys.stderr)
        return EXIT_GIT
    sys.stdout.write(text)
    if args.report is not None:
        args.report.write_text(text, encoding="utf-8")
    return outcome.code


if __name__ == "__main__":
    sys.exit(main())
