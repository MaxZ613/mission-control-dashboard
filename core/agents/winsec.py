"""Windows security helpers for the collector, by SID (never by group name), through ctypes. No dependency.

Three jobs:
  * harden_dir(path) / harden_file(path): owner = the current user; a PROTECTED DACL (inheritance off) with exactly three
    allow entries: the user's SID, SYSTEM (S-1-5-18) and BUILTIN\\Administrators (S-1-5-32-544). Folders give the entries
    to new children (OI)(CI). A1 used icacls with group NAMES, which breaks on a localised Windows ("Administratoren").
  * check_private(path): read the owner and the DACL and FAIL CLOSED unless every allow entry is one of those three SIDs,
    the user's own entry is there and the owner is one of the three. No DACL (a NULL DACL means "everyone"), an ACE type
    this code does not understand, or a read error all refuse. Deny entries only remove access and are ignored.
  * process liveness: a pid is alive only if OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) works, the process has not
    exited (a terminated process whose handle someone still holds can still be opened) AND its creation time (FILETIME,
    100 ns since 1601) equals the registry's `procStart` exactly. Gone, access denied, exited, or a different start time
    (the pid was reused) all mean NOT alive. Nothing else about the process is ever read (never its command line).

Every function that touches the OS takes an injectable reader, so the decision logic is tested with fakes and the tests never
change a real ACL. Error messages name the check, never a path or an ACL listing.
"""

import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

SYSTEM_SID = "S-1-5-18"
ADMINS_SID = "S-1-5-32-544"

# ACE types (winnt.h). Allow-type entries grant access; deny-type entries only remove it.
ALLOW_TYPES = frozenset({0x0, 0x5, 0x9, 0xB})  # ACCESS_ALLOWED, _OBJECT, _CALLBACK, _CALLBACK_OBJECT
DENY_TYPES = frozenset({0x1, 0x6, 0xA, 0xC})  # ACCESS_DENIED, _OBJECT, _CALLBACK, _CALLBACK_OBJECT
OBJECT_TYPES = frozenset({0x5, 0x6, 0xB, 0xC})  # these carry a Flags word and optional GUIDs before the SID

PROC_START_RX = re.compile(r"[0-9]{1,20}")  # the registry writes procStart as a decimal FILETIME string (shape probe, A2)
MAX_FILETIME = 2 ** 63 - 1


class NotPrivate(Exception):
    """A folder or file is (or may be) readable by someone other than the user, SYSTEM and Administrators."""


class SecurityError(Exception):
    """An ACL could not be read or written. The message names the operation only."""


@dataclass(frozen=True)
class AceInfo:
    ace_type: int
    sid: str | None  # string SID ("S-1-5-..."), None when the entry could not be parsed
    flags: int = 0
    mask: int = 0


@dataclass(frozen=True)
class SecurityInfo:
    owner: str | None
    dacl_present: bool  # False also for a NULL DACL: both mean "everyone has full access"
    aces: tuple = ()


# --- the decision (pure; tested with fakes) ------------------------------------------------------------------------------
def evaluate(info: SecurityInfo, user_sid: str) -> None:
    """Raise NotPrivate unless `info` describes a user-only object. Pure: no OS access."""
    allowed = {user_sid, SYSTEM_SID, ADMINS_SID}
    if not info.dacl_present:
        raise NotPrivate("no access list (everyone has access)")
    if not info.aces:
        raise NotPrivate("no access entries could be read")
    seen_user = False
    for ace in info.aces:
        if ace.ace_type in DENY_TYPES:
            continue
        if ace.ace_type not in ALLOW_TYPES or ace.sid is None:
            raise NotPrivate("an access entry could not be understood")
        if ace.sid not in allowed:
            raise NotPrivate("readable by another principal")
        seen_user = seen_user or ace.sid == user_sid
    if not seen_user:
        raise NotPrivate("no access entry for the user")
    if info.owner not in allowed:
        raise NotPrivate("owned by another principal")


def check_private(path, *, reader=None, user_sid: str | None = None) -> None:
    """Fail closed (NotPrivate) unless `path` (a folder or a file) is private to the user. Reads only."""
    if sys.platform != "win32" and reader is None:
        _check_private_posix(Path(path))
        return
    reader = reader or read_security
    try:
        info = reader(Path(path))
        sid = user_sid or current_user_sid()
    except (OSError, SecurityError) as error:
        raise NotPrivate(f"the access list could not be read ({type(error).__name__})") from None
    evaluate(info, sid)


def _check_private_posix(path: Path) -> None:  # pragma: no cover - the project runs on Windows
    st = os.stat(path)
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise NotPrivate("readable by another principal")


def dir_sddl(user_sid: str) -> str:
    return f"D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


def file_sddl(user_sid: str) -> str:
    return f"D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)(A;;FA;;;BA)"


def harden_dir(path, *, writer=None, user_sid: str | None = None) -> None:
    """Owner = the user; protected DACL: user, SYSTEM, Administrators (by SID), inherited by new children."""
    _harden(Path(path), dir_sddl, writer, user_sid, 0o700)


def harden_file(path, *, writer=None, user_sid: str | None = None) -> None:
    _harden(Path(path), file_sddl, writer, user_sid, 0o600)


def _harden(path: Path, sddl_for, writer, user_sid, mode) -> None:
    if sys.platform != "win32" and writer is None:  # pragma: no cover
        os.chmod(path, mode)
        return
    sid = user_sid or current_user_sid()
    (writer or write_security)(path, sid, sddl_for(sid))


# --- liveness ------------------------------------------------------------------------------------------------------------
def parse_proc_start(value) -> int | None:
    """The registry's procStart (a decimal FILETIME string; an int is accepted too) as an int, else None."""
    if type(value) is int:
        return value if 0 < value <= MAX_FILETIME else None
    if isinstance(value, str) and PROC_START_RX.fullmatch(value):
        number = int(value)
        return number if 0 < number <= MAX_FILETIME else None
    return None


LIVENESS_REASONS = frozenset({"alive", "bad_pid", "bad_proc_start", "no_proc_start", "gone", "exited", "start_mismatch"})


def liveness(pid, proc_start, *, reader=None) -> str:
    """"alive" only if the process `pid` is running now AND was created at exactly `proc_start` (FILETIME); otherwise a
    FIXED reason: bad_pid, bad_proc_start, gone (no such process, or access denied), exited, start_mismatch (pid reused)."""
    if type(pid) is not int or not 0 < pid < 2 ** 32:
        return "bad_pid"
    expected = parse_proc_start(proc_start)
    if expected is None:
        return "bad_proc_start"
    observed = (reader or process_state)(pid)
    if observed is None:  # gone, or access denied: not provably alive
        return "gone"
    created, running = observed
    if not running:
        return "exited"
    return "alive" if created == expected else "start_mismatch"


def is_alive(pid, proc_start, *, reader=None) -> bool:
    return liveness(pid, proc_start, reader=reader) == "alive"


# --- ctypes (Windows only) --------------------------------------------------------------------------------------------------
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    _SE_FILE_OBJECT = 1
    _OWNER_INFO = 0x1
    _DACL_INFO = 0x4
    _PROTECTED_DACL = 0x80000000
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _SDDL_REVISION_1 = 1
    _PROCESS_QUERY_LIMITED = 0x1000
    _SYNCHRONIZE = 0x00100000
    _STILL_ACTIVE = 259
    _WAIT_TIMEOUT = 0x102
    _WAIT_OBJECT_0 = 0x0

    PSID = ctypes.c_void_p
    PACL = ctypes.c_void_p
    PSD = ctypes.c_void_p

    class _ACL(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte), ("AclSize", wintypes.WORD),
                    ("AceCount", wintypes.WORD), ("Sbz2", wintypes.WORD)]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]

    _advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(PSID),
                                              ctypes.POINTER(PSID), ctypes.POINTER(PACL), ctypes.POINTER(PACL),
                                              ctypes.POINTER(PSD)]
    _advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, PSID, PSID, PACL, PACL]
    _advapi.GetAce.restype = wintypes.BOOL
    _advapi.GetAce.argtypes = [PACL, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi.ConvertSidToStringSidW.argtypes = [PSID, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi.ConvertStringSidToSidW.restype = wintypes.BOOL
    _advapi.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(PSID)]
    _advapi.IsValidSid.restype = wintypes.BOOL
    _advapi.IsValidSid.argtypes = [PSID]
    _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(PSD), ctypes.POINTER(wintypes.ULONG)]
    _advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    _advapi.GetSecurityDescriptorDacl.argtypes = [PSD, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(PACL),
                                                  ctypes.POINTER(wintypes.BOOL)]
    _advapi.OpenProcessToken.restype = wintypes.BOOL
    _advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _advapi.GetTokenInformation.restype = wintypes.BOOL
    _advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
    _kernel.LocalFree.restype = ctypes.c_void_p
    _kernel.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.GetProcessTimes.restype = wintypes.BOOL
    _kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel.WaitForSingleObject.restype = wintypes.DWORD
    _kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]

    def _sid_str(psid) -> str | None:
        if not psid or not _advapi.IsValidSid(psid):
            return None
        out = wintypes.LPWSTR()
        if not _advapi.ConvertSidToStringSidW(psid, ctypes.byref(out)):
            return None
        try:
            return out.value
        finally:
            _kernel.LocalFree(out)

    _user_sid_cache: list[str] = []

    def current_user_sid() -> str:
        """The SID of the user this process runs as (the token's user, also when elevated)."""
        if _user_sid_cache:
            return _user_sid_cache[0]
        token = wintypes.HANDLE()
        if not _advapi.OpenProcessToken(_kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
            raise SecurityError("cannot open the process token")
        try:
            size = wintypes.DWORD()
            _advapi.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            buf = ctypes.create_string_buffer(max(size.value, 64))
            if not _advapi.GetTokenInformation(token, _TOKEN_USER, buf, len(buf), ctypes.byref(size)):
                raise SecurityError("cannot read the token user")
            sid = _sid_str(ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0])  # TOKEN_USER.User.Sid
        finally:
            _kernel.CloseHandle(token)
        if not sid:
            raise SecurityError("cannot read the token user")
        _user_sid_cache.append(sid)
        return sid

    def _ace_sid(ace_ptr: int, ace_type: int, size: int):
        """The SID inside an ACE. Basic and callback ACEs: header(4) + mask(4) + SID. Object ACEs: + flags(4) and up to two
        16-byte GUIDs, present according to the flags."""
        offset = 8
        if ace_type in OBJECT_TYPES:
            flags = ctypes.c_uint32.from_address(ace_ptr + 8).value
            offset = 12 + (16 if flags & 0x1 else 0) + (16 if flags & 0x2 else 0)
        if offset + 8 > size:  # a SID is at least 8 bytes: an ACE too small to hold one is not understood
            return None
        return _sid_str(ctypes.c_void_p(ace_ptr + offset))

    def read_security(path: Path) -> SecurityInfo:
        """Owner and DACL of a file or folder (read-only)."""
        owner, dacl, sd = PSID(), PACL(), PSD()
        code = _advapi.GetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT, _OWNER_INFO | _DACL_INFO, ctypes.byref(owner),
                                             None, ctypes.byref(dacl), None, ctypes.byref(sd))
        if code != 0:
            raise SecurityError("cannot read the access list")
        try:
            if not dacl.value:  # NULL DACL
                return SecurityInfo(_sid_str(owner), False, ())
            acl = _ACL.from_address(dacl.value)
            aces = []
            for index in range(acl.AceCount):
                ace = ctypes.c_void_p()
                if not _advapi.GetAce(dacl, index, ctypes.byref(ace)):
                    aces.append(AceInfo(-1, None))
                    continue
                header = _ACE_HEADER.from_address(ace.value)
                mask = ctypes.c_uint32.from_address(ace.value + 4).value
                sid = _ace_sid(ace.value, header.AceType, header.AceSize) \
                    if header.AceType in ALLOW_TYPES | DENY_TYPES else None
                aces.append(AceInfo(header.AceType, sid, header.AceFlags, mask))
            return SecurityInfo(_sid_str(owner), True, tuple(aces))
        finally:
            _kernel.LocalFree(sd)

    def write_security(path: Path, user_sid: str, sddl: str) -> None:
        """Set the owner to `user_sid` and the DACL to the one in `sddl`, protected (no inheritance from above)."""
        sd = PSD()
        if not _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION_1, ctypes.byref(sd),
                                                                           None):
            raise SecurityError("cannot build the access list")
        owner = PSID()
        try:
            present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), PACL()
            if not _advapi.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) \
                    or not present or not dacl.value:
                raise SecurityError("cannot build the access list")
            if not _advapi.ConvertStringSidToSidW(user_sid, ctypes.byref(owner)):
                raise SecurityError("cannot build the owner")
            code = _advapi.SetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT, _OWNER_INFO | _DACL_INFO | _PROTECTED_DACL,
                                                 owner, None, dacl, None)
            if code != 0:
                raise SecurityError("cannot set the access list")
        finally:
            if owner.value:
                _kernel.LocalFree(owner)
            _kernel.LocalFree(sd)

    def process_state(pid: int):
        """(creation FILETIME, running) for `pid`, or None if it cannot be opened (gone or access denied)."""
        handle = _kernel.OpenProcess(_PROCESS_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        synchronize = bool(handle)
        if not handle:
            handle = _kernel.OpenProcess(_PROCESS_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel_t, user_t = (wintypes.FILETIME() for _ in range(4))
            if not _kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel_t),
                                           ctypes.byref(user_t)):
                return None
            if synchronize:
                running = _kernel.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
            else:  # no SYNCHRONIZE right: fall back to the exit code (a process that exited with 259 would look running)
                code = wintypes.DWORD()
                running = bool(_kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == _STILL_ACTIVE
            return (created.dwHighDateTime << 32) | created.dwLowDateTime, running
        finally:
            _kernel.CloseHandle(handle)
else:  # pragma: no cover - the project runs on Windows; these keep imports working elsewhere

    def current_user_sid() -> str:
        return f"uid:{os.getuid()}"

    def read_security(path: Path) -> SecurityInfo:
        raise SecurityError("not supported on this platform")

    def write_security(path: Path, user_sid: str, sddl: str) -> None:
        raise SecurityError("not supported on this platform")

    def process_state(pid: int):
        return None


def is_regular_file(path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False
