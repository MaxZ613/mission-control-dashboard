"""Read-only file access that never gets in an agent's way, and that refuses links.

Python's open() on Windows does NOT share the DELETE right, so a watcher holding a transcript open would make the
agent's own cleanup, rotation or rename fail with a sharing violation. Two defences, both used:
  1. callers open, read to the end and close on every poll; no handle is held between polls;
  2. on Windows the handle itself is created with FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE (CreateFileW
     through ctypes), so even during a read another process can append, rename or delete the file.

Symbolic links and junctions are refused (a link planted in a watched folder must not redirect a read).
Every read of agent data goes through open_shared_read(); the read-scope tests instrument it.
"""

import os
import stat
import sys
from typing import BinaryIO

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def lstat_file(path) -> os.stat_result:
    """lstat of a regular file; raises OSError for a missing file and PermissionError for a link or a non-file."""
    st = os.lstat(path)
    if is_link(st) or not stat.S_ISREG(st.st_mode):
        raise PermissionError("not a regular file")
    return st


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                      wintypes.DWORD, wintypes.HANDLE]
    _GENERIC_READ = 0x80000000
    _SHARE_ALL = 0x1 | 0x2 | 0x4  # READ | WRITE | DELETE
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    # A8 (security review L3): the open itself never follows a link. Callers lstat first, but a file swapped for a link
    # between that lstat and this open would otherwise be followed; with this flag the handle is the link itself, which
    # the check below refuses
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID = ctypes.c_void_p(-1).value

    def open_shared_read(path) -> BinaryIO:
        handle = _kernel32.CreateFileW(str(path), _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING,
                                       _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT, None)
        if handle is None or handle == _INVALID:
            code = ctypes.get_last_error()
            if code in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
                raise FileNotFoundError(code, "not found")
            if code in (5, 32):  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION
                raise PermissionError(code, "not readable")
            raise OSError(code, "cannot open")
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(handle))
            raise
        return _plain_file(fd)
else:  # a POSIX unlink never fails because of an open reader

    def open_shared_read(path) -> BinaryIO:
        return _plain_file(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)))  # A8 (L3): a final link is refused


def _plain_file(fd: int) -> BinaryIO:
    """A8 (L3): what was opened is a regular file and no link (fstat of the handle: no race left); else closed, refused."""
    try:
        st = os.fstat(fd)
        if is_link(st) or not stat.S_ISREG(st.st_mode):
            raise PermissionError("not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def chain_ok(chain) -> bool:
    """A3d: every folder of a root's chain exists and is a plain folder, no link or junction (lstat: never followed). The
    adapters call it before listing or opening anything below an extra root, so a link planted anywhere above a file
    since the last discovery refuses the read."""
    for folder in chain:
        try:
            st = os.lstat(folder)
        except OSError:
            return False
        if is_link(st) or not stat.S_ISDIR(st.st_mode):
            return False
    return True
