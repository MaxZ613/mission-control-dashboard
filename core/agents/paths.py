"""Where the event store lives, and whether that folder is private to the user.

The store holds agent metadata, so it must not sit anywhere other principals can read: not the repo, not ~/.gemini or
~/.codex (their ACLs grant CodexSandboxUsers read access). The default is %LOCALAPPDATA%\\MissionControl\\agents\\.

Nothing in step A1 calls default_path() for real or touches a real ACL: check_private takes an injectable ACL reader (the
default shells out to `icacls <dir>`, read-only) and harden_dir takes an injectable runner (the only function that ever
changes an ACL, and only when a later step calls it on the store's own folder).
"""

import getpass
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import winsec

STORE_FILE = "events.sqlite3"
STORE_SUBDIR = Path("MissionControl") / "agents"


class StorePathError(Exception):
    pass


class InsecureStoreDir(StorePathError):
    """The store folder can be read by a principal other than the user, SYSTEM and Administrators."""


def default_path(env=None) -> Path:
    env = os.environ if env is None else env
    base = env.get("LOCALAPPDATA")
    if not base:
        raise StorePathError("LOCALAPPDATA is not set")
    return Path(base) / STORE_SUBDIR / STORE_FILE


@dataclass(frozen=True)
class Ace:
    principal: str
    rights: str  # the raw "(I)(OI)(CI)(F)" text


_ACE = re.compile(r"(?P<who>\S.*?):(?P<rights>(?:\([A-Za-z0-9,]+\))+)\s*$")
_SYSTEM_SIDS = {"S-1-5-18", "S-1-5-32-544"}  # SYSTEM, BUILTIN\Administrators


def parse_icacls(output: str, path: str) -> list[Ace]:
    """Parse `icacls <path>` output: the first line starts with the path, the others are indented ACEs."""
    aces = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith(path):
            line = line[len(path):].strip()
        match = _ACE.match(line)
        if match:
            aces.append(Ace(match.group("who").strip(), match.group("rights")))
    return aces


def read_acl(path: Path, run=subprocess.run) -> list[Ace]:
    """Read-only: `icacls <path>`. Raises StorePathError if it cannot be read."""
    try:
        result = run(["icacls", str(path)], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise StorePathError(f"cannot read the ACL ({type(error).__name__})") from None
    if result.returncode != 0:
        raise StorePathError("cannot read the ACL")
    return parse_icacls(result.stdout, str(path))


def _allowed_principals(user: str, domain: str | None) -> set[str]:
    names = {"system", "nt authority\\system", "builtin\\administrators", "creator owner", user.lower()}
    if domain:
        names.add(f"{domain}\\{user}".lower())
    return names


def check_private(path: Path, *, acl_reader=None, user: str | None = None, domain: str | None = None) -> None:
    """Refuse (InsecureStoreDir) unless every ACE on the store's folder belongs to the user, SYSTEM or Administrators.
    Deny entries are ignored (they only remove access). Anything unrecognised fails closed.

    Since A2 the DEFAULT check is winsec.check_private: it reads the DACL itself and compares SIDs, so a localised
    Administrators group name no longer matters. Passing `acl_reader` (an icacls-style reader of name-based entries) keeps
    A1's name-based logic below, which A1's tests exercise; nothing in the product passes one."""
    folder = Path(path)
    if folder.suffix in (".sqlite3", ".db"):  # given the store file: check its folder
        folder = folder.parent
    if acl_reader is None:
        try:
            winsec.check_private(folder)
        except winsec.NotPrivate as error:
            raise InsecureStoreDir(f"the store folder is not private: {error}") from None
        return
    user = user or getpass.getuser()
    domain = os.environ.get("USERDOMAIN") if domain is None else domain
    allowed = _allowed_principals(user, domain)
    aces = acl_reader(folder)
    if not aces:  # an empty or unparsable ACL proves nothing: fail closed
        raise InsecureStoreDir("no access entries could be read for the store folder")
    seen_user = False
    for ace in aces:
        if "(DENY)" in ace.rights.upper():
            continue
        who = ace.principal.strip().lower()
        if who in allowed or ace.principal.strip().upper() in _SYSTEM_SIDS:
            seen_user = seen_user or who in (user.lower(), f"{domain}\\{user}".lower())
            continue
        raise InsecureStoreDir("the store folder is readable by another principal")
    if not seen_user:  # the user must own the folder in the ACL (harden_dir grants it explicitly)
        raise InsecureStoreDir("the store folder has no access entry for the user")


def harden_dir(path: Path, *, run=None, user: str | None = None) -> None:
    """Make a folder user-only. Since A2 the default is winsec.harden_dir (by SID: user, SYSTEM, Administrators; protected,
    inherited by children). Passing `run` keeps A1's icacls command (A1's tests); nothing in the product passes one."""
    if run is None:
        try:
            winsec.harden_dir(path)
        except (OSError, winsec.SecurityError):
            raise StorePathError("could not restrict the store folder") from None
        return
    user = user or getpass.getuser()
    command = ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "/grant:r", "SYSTEM:(OI)(CI)F"]
    result = run(command, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode != 0:
        raise StorePathError("could not restrict the store folder")
