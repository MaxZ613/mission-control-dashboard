"""5.2 SL: ONE rule for a pytest run's scope ("suite" or "focused"), stdlib only.

Two sides label a pytest run and must agree, or the board never matches a run's live progress file to its item:
  * the collector's transcript adapter reads the COMMAND WORDS of a test command (classify_scope);
  * the pytest recorder (tools/test_record_pytest.py) reads pytest's own invocation words.
Both call `pytest_focused(words)`, the words after `pytest` (or a Python's `-m pytest`). The recorder feeds it
`config.invocation_params.args` (the same words the shell gave pytest); a test hands both sides the same shapes.

A pytest run is "suite" only when it runs the whole suite: every word after `pytest` is an option that neither selects
nor stops early (`-n 6`, `-q`, `--tb=short`, `-p no:x`, `--ignore x`, `--deselect a::b`, `-W ignore::X`, `--cov`), such
an option's value, a redirect, or the suite root (`tests`, `.`, a path ending in `/tests`). Anything else is "focused":
a folder, file or node id, `-k`, `-m` (a marker), `--lf`, `--sw`, `-x` (also inside `-xq`), `--maxfail`, `--co`, and any
word it cannot place (an unknown option's separate value too: an unknown shape is never filed as a full suite).

Also here (5.2 SL): `checkout_where`, how a test item names the checkout it ran in without storing a path.
"""

from __future__ import annotations

import hashlib
import re

SCOPE_SUITE, SCOPE_FOCUSED = "suite", "focused"

SCOPE_VALUE_OPTIONS = frozenset({"-c", "--config", "--ignore", "--ignore-glob", "--deselect", "--rootdir", "-p",
                                 "--basetemp", "-o", "--confcutdir", "--junitxml", "--junit-xml", "--cov-config",
                                 "--outputFile", "--output", "--reporter", "--project", "--dir", "--root", "-r",
                                 "-W", "--pythonwarnings"})  # (5.2 TL: a warning filter, `-W ignore::X`, names no test)
REDIRECT_RX = re.compile(r"^(?:\d|&)?>>?|^<")
REDIRECT_TARGET_WORDS = (">", ">>", "<", "1>", "2>", "1>>", "2>>", "&>")  # a redirect whose target is the next word

PYTEST_PROGRAMS = frozenset({"pytest", "py.test"})
PYTEST_VALUE_OPTIONS = SCOPE_VALUE_OPTIONS | frozenset({
    "-n", "--numprocesses", "--dist", "--maxprocesses", "--tx", "--timeout", "--timeout-method", "--durations",
    "--durations-min", "--tb", "--capture", "--color", "--code-highlight", "--import-mode", "--log-level",
    "--log-cli-level", "--log-file", "--log-file-level", "--log-format", "--log-date-format", "--cov", "--cov-report",
    "--cov-fail-under", "--cache-dir", "--override-ini", "--show-capture", "--doctest-glob", "--junit-prefix",
    "--max-worker-restart", "--verbosity", "--cov-context", "--log-cli-format", "--log-cli-date-format",
    "--log-file-mode", "--log-disable", "--rsyncdir"})
PYTEST_SELECTING = frozenset({"--lf", "--last-failed", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
                              "--exitfirst", "--maxfail", "--co", "--collect-only"})
PYTEST_SHORT_FLAGS = frozenset("qvslx")  # pytest's one-letter flags that take no value (they group: `-xq`)
SUITE_ROOTS = frozenset({"", ".", "tests"})  # (pytest.ini: testpaths = tests)


def is_suite_root(word: str) -> bool:
    path = word.replace("\\", "/").rstrip("/")  # (`./tests` ends in `/tests`; `./` is `.`)
    return path in SUITE_ROOTS or path.endswith("/tests")


def pytest_focused(args) -> bool:
    """True unless pytest's own words run the whole suite (see the module docstring)."""
    skip = False
    for word in (str(a) for a in args or ()):
        if skip:  # an option's value, or a redirect's target (never an option: `--cov -x`, --cov's value is optional)
            skip = False
            if not word.startswith("-"):
                continue
        if REDIRECT_RX.match(word):
            skip = word in REDIRECT_TARGET_WORDS
            continue
        if word.startswith("--"):
            name = word.split("=", 1)[0]
            if name in PYTEST_SELECTING:
                return True
            skip = "=" not in word and name in PYTEST_VALUE_OPTIONS
            continue
        if word.startswith("-") and len(word) > 1:
            if word[:2] in ("-k", "-m"):
                return True  # a keyword or a marker (`-k x`, `-kx`, `-m slow`, `-mslow`)
            if word in PYTEST_VALUE_OPTIONS:
                skip = True
                continue
            for ch in word[1:]:  # a group of flags (`-xq`); a value glued to its option (`-n6`, `-rx`) ends it
                if ch == "x":
                    return True
                if ch not in PYTEST_SHORT_FLAGS:
                    break
            continue
        if not is_suite_root(word):
            return True  # a folder, a file, a node id, or a word it cannot place
    return False


def pytest_scope(args) -> str:
    return SCOPE_FOCUSED if pytest_focused(args) else SCOPE_SUITE


# --- which checkout a test run ran in ---------------------------------------------------------------------------------------
# A transcript's cwd is attacker-writable and is stored only as a salted hash, which the dashboard's server cannot
# recompute (the salt stays in the collector). So a test item says WHERE it ran in a salt-free, path-free word, only for
# a checkout the reader already trusts: "main" (the main checkout, any folder in it) or "wt-<12 hex>" (a side-session
# worktree `<main>/.claude/worktrees/<name>`; the hex is a digest of the folded folder name, random-looking, and the
# name itself is never kept). Any other cwd has no such word. Pure string work: nothing is opened or listed.
WORKTREES = (".claude", "worktrees")
WHERE_MAIN = "main"
WHERE_RX = re.compile(r"main|wt-[0-9a-f]{12}")


def worktree_where(name: str) -> str:
    """The word for the side-session worktree folder called `name` (case folded: Windows paths ignore case)."""
    return "wt-" + hashlib.sha256(name.casefold().encode("utf-8", "replace")).hexdigest()[:12]


def _parts(path) -> list[str] | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    text = path.replace("\\", "/")
    if not (text.startswith("/") or re.match(r"^[A-Za-z]:/", text)):
        return None  # relative: not a usable checkout
    return [p.casefold() for p in text.split("/") if p not in ("", ".")]


def main_checkout_text(path: str) -> str:
    """`path`'s main checkout as text: the folder above `.claude/worktrees/<name>` when `path` is such a side-session
    worktree, else `path`. Pure string work."""
    parts = path.replace("\\", "/").rstrip("/").split("/")
    if len(parts) >= 3 and tuple(p.casefold() for p in parts[-3:-1]) == WORKTREES:
        return "/".join(parts[:-3])
    return path


def checkout_where(cwd, main) -> str | None:
    """The `where` word for a command run in `cwd` when `main` is the main checkout's folder: "main", "wt-<hex>", or None
    (another folder, a relative or odd path, `..` anywhere)."""
    c, m = _parts(cwd), _parts(main)
    if c is None or m is None or ".." in c or len(c) < len(m) or c[:len(m)] != m:
        return None
    rest = c[len(m):]
    if tuple(rest[:2]) == WORKTREES:
        return worktree_where(rest[2]) if len(rest) >= 3 else None
    return WHERE_MAIN
