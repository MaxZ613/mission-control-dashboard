"""Stage 5.2 step WF: a click back into the Claude window counts as seeing the chat that is open there.

The desktop app records lastFocusedAt only when the user switches from one chat to another inside the app; clicking away
to another program and back records nothing. This module notices the other half: a Claude desktop window BECOMING the
foreground window (from another program, or from no foreground window at all) and then STAYING in front for DWELL_S
(5.2 WD: a passing glance is no look). The collector then marks the chat that is open in that app when the wait ends (the
desktop index's newest lastFocusedAt among that app's sessions, read then) as focused at that moment
(ClaudeDesktopIndexAdapter.focus_now): the same run.info.last_focused_ts fact Your turn already reads.

What is read, and what is kept (docs/briefs/s5-2-window-focus.md):
  * Only the PROGRAM in front: GetForegroundWindow -> GetWindowThreadProcessId -> OpenProcess(PROCESS_QUERY_LIMITED_
    INFORMATION) -> QueryFullProcessImageNameW, through ctypes (stdlib only). Never a window title, never a window class.
  * The image path is matched against a fixed set at once (classify) and dropped: the reader returns one of the fixed
    kinds below. No path, no other program's name, no window handle and no pid is stored, logged or returned.
  * A read that fails, raises or is unavailable (not Windows, a locked screen's desktop, a non-interactive session) is
    UNKNOWN: nothing happens, and only a counter moves (FocusWatch.stats).
  * Tests inject a fake reader at one seam (FocusWatch(reader=...)); the real reader refuses to run under pytest, so no test
    touches the real window state.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass

APP_CLAUDE = "claude"  # the Claude desktop app (its Code tab's sessions are under Claude-Data)
APP_CLAUDE_3P = "claude-3p"  # the enterprise install (its sessions are under Claude-3p and .claude-desktop-lab)
OTHER = "other"  # some other program is in front (which one is never kept)
NONE = "none"  # no foreground window (a switch in progress, the lock screen, a minimised-everything desktop)
APPS = frozenset({APP_CLAUDE, APP_CLAUDE_3P})
KINDS = frozenset({*APPS, OTHER, NONE})  # everything a reader may answer (None: unknown, the read failed)

POLL_S = 1.0  # the foreground is read this often (measured cost: docs/briefs/s5-2-window-focus-report.md)
DWELL_S = 3.0  # 5.2 WD: a click back is a look only once a Claude window has stayed in front this long. The dashboard's
# open link brings the window forward still showing the chat that was open there, and the app switches to the clicked
# chat a moment later (about 0.4 s in the user's report): a mark made at once went to that first chat, which was only
# glimpsed. 3 s is several times that switch and still far shorter than reading a finished turn, so a real look counts.
# With a read every POLL_S, the window must be seen in front on DWELL_S / POLL_S + 1 reads in a row (3 to 4 s in all)
MIN_GAP_S = 5.0  # the rate bound: at most one mark per app per this many seconds; a click back whose wait would end
# inside the gap waits to the gap's end and is kept only if that app stayed in front (so a real look is never lost)

# The fixed set (lower-cased image paths). The desktop app's own executable is `claude.exe` in its install folder: the
# MSIX package (WindowsApps\Claude_<version>_<arch>__<publisher>\app\claude.exe) or the older per-user install
# (AnthropicClaude\app-<version>\claude.exe). The enterprise install is told apart only when its executable lives under a
# Claude-3p folder; Claude Code's own CLI builds (also claude.exe, under ...\claude-code\ or ...\claude-code-vm\) are never
# a desktop window and never match.
_EXE = "claude.exe"
_CLI_MARKERS = ("\\claude-code\\", "\\claude-code-vm\\")
_3P_MARKER = "\\claude-3p\\"
_DESKTOP_MARKERS = ("\\windowsapps\\claude_", "\\anthropicclaude\\app-")


def classify(image_path) -> str:
    """The fixed kind of the program whose full image path this is: APP_CLAUDE_3P, APP_CLAUDE or OTHER (anything that is
    not a str, empty, or matches nothing). Pure: the path is only compared, never kept."""
    if not isinstance(image_path, str) or not image_path:
        return OTHER
    path = image_path.replace("/", "\\").lower()
    if path.rsplit("\\", 1)[-1] != _EXE or any(m in path for m in _CLI_MARKERS):
        return OTHER
    if _3P_MARKER in path:
        return APP_CLAUDE_3P
    if any(m in path for m in _DESKTOP_MARKERS):
        return APP_CLAUDE
    return OTHER


def _under_test() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                     ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _QUERY_LIMITED = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION: no read of the process's memory, no other right
    _PATH_CHARS = 1024

    def _image_kind(pid: int) -> str | None:
        """The fixed kind of the process `pid`: its image path is read into a local buffer, classified, and dropped."""
        handle = _kernel32.OpenProcess(_QUERY_LIMITED, False, pid)
        if not handle:
            return None  # review 6: unknown (an elevated program, a transient failure): never a false "left Claude"
        try:
            size = wintypes.DWORD(_PATH_CHARS)
            buffer = ctypes.create_unicode_buffer(_PATH_CHARS)
            if not _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return None
            return classify(buffer.value)
        finally:
            _kernel32.CloseHandle(handle)

    def read_foreground() -> str | None:
        """The real reader: the fixed kind of the program in front, NONE without a foreground window, None (unknown)
        when a call fails. Refused under pytest (raises RuntimeError, which FocusWatch counts as a failed read)."""
        if _under_test():
            raise RuntimeError("the real foreground is not read in tests")
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return NONE
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None  # the window went away between the two calls: unknown, not "nothing in front"
        return _image_kind(pid.value)
else:  # pragma: no cover - the collector runs on Windows; elsewhere the window rule is simply off
    def read_foreground() -> str | None:
        return None


@dataclass
class FocusStats:
    polls: int = 0
    read_errors: int = 0  # the reader raised
    unknown: int = 0  # the reader answered None (or a value outside KINDS, counted here too)
    came_to_front: int = 0  # transitions to a Claude app (before the dwell and the rate bound)
    marks: int = 0  # marks handed on (after the dwell and the rate bound)
    deferred: int = 0  # transitions whose wait the rate bound held past DWELL_S, to MIN_GAP_S after the previous mark
    dropped: int = 0  # waiting marks dropped because their app left the front before the wait ended (5.2 WD: at once)
    unsure: int = 0  # 5.2 WD: waiting marks dropped because a read in the wait failed, was unknown or a lone "none"
    brief_none: int = 0  # a lone "no foreground window" read (a window activating or closing): treated as unknown

    def as_counts(self) -> dict[str, int]:
        return dict(vars(self))


NONE_HOLD = 3  # review 4 (fix round 5: 3): "nothing in front" counts as having left Claude only after this many reads in
# a row (Windows reports no foreground window for a moment while a window activates or closes, e.g. a Claude menu or
# dialog closing). A secure-desktop prompt (UAC) that stays up longer than that still counts as leaving Claude


class FocusWatch:
    """Turns foreground reads into "the user is looking at this Claude app" moments, at most one per app per MIN_GAP_S.

    poll() reads the foreground once (when due: every POLL_S) and returns (app kind, at) when a Claude app that came to
    the front has stayed there for its wait, else None. The wait (5.2 WD) runs from the read that first saw the app in
    front: DWELL_S, or longer when the rate bound holds it to MIN_GAP_S after that app's previous mark. The mark is handed
    on only if EVERY read in the wait saw that app in front: another program, the other Claude app or nothing in front
    (NONE_HOLD reads) drops it at once, and so does a failed, unknown or lone "none" read (it cannot show the window
    stayed; Your turn shows when in doubt). A click back after a dropped wait starts a new one. `at` (epoch seconds) is
    the wall time of the read that ended the wait: the window has been in front for the whole wait by then, and the
    collector has the index read the chat open at that moment (so a chat switch inside the wait marks only the chat the
    user ended on, and a turn ending after `at` waits for the next look).
    The first known answer is a baseline: a Claude window already in front when the collector starts is not a new look.
    A failed or unknown read never changes the held kind (the previous known answer stands), so Claude -> unknown ->
    Claude is no transition; so is a lone "nothing in front" (NONE_HOLD). Only the last known KIND is held (one of KINDS)
    and monotonic times, never anything else from the read."""

    def __init__(self, reader=None, *, mono=time.monotonic, wall=time.time, every: float = POLL_S,
                 min_gap: float = MIN_GAP_S, dwell: float = DWELL_S):
        self.reader = reader if reader is not None else read_foreground
        self.mono, self.wall = mono, wall
        self.every = every
        self.min_gap = min_gap
        self.dwell = dwell
        self.stats = FocusStats()
        self.front: str | None = None  # the last known kind (KINDS), or None before the first known read
        self._due = -1e18
        self._nones = 0  # NONE reads in a row
        self._last_mark: dict[str, float] = {}  # app kind -> when its last mark was handed on (monotonic)
        self._pending: dict[str, float] = {}  # app kind -> when its wait ends (monotonic): a click back being confirmed

    def poll(self) -> tuple | None:
        now = self.mono()
        if now < self._due:
            return None
        self._due = now + self.every
        self.stats.polls += 1
        try:
            kind = self.reader()
        except Exception:  # noqa: BLE001 - any failure of the OS read is "unknown": nothing happens but a counter
            self.stats.read_errors += 1
            return self._unsure()
        if kind not in KINDS:
            self.stats.unknown += 1
            return self._unsure()
        self._nones = self._nones + 1 if kind == NONE else 0
        if kind == NONE and self._nones < NONE_HOLD and self.front is not None:
            self.stats.brief_none += 1
            return self._unsure()
        before, self.front = self.front, kind
        if before is not None and kind in APPS and before != kind:
            self.stats.came_to_front += 1
            due = now + self.dwell
            last = self._last_mark.get(kind)
            if last is not None and last + self.min_gap > due:
                self.stats.deferred += 1
                due = last + self.min_gap
            self._pending[kind] = due
        return self._release(now)

    def _unsure(self) -> None:
        """5.2 WD: a read that tells nothing drops every waiting mark: it cannot show the window stayed in front."""
        if self._pending:
            self.stats.unsure += len(self._pending)
            self._pending.clear()
        return None

    def _release(self, now: float) -> tuple | None:
        """A waiting mark whose app is no longer in front is dropped; one whose wait is over (its app seen in front on
        every read since its click back) is handed on, stamped with the wall time of this read."""
        for kind, due in sorted(self._pending.items()):
            if self.front != kind:
                del self._pending[kind]
                self.stats.dropped += 1
            elif now >= due:
                del self._pending[kind]
                self._last_mark[kind] = now
                self.stats.marks += 1
                return kind, self.wall()
        return None
