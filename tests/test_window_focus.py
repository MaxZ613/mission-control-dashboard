"""Stage 5.2 step WF (docs/briefs/s5-2-window-focus.md): a click back into the Claude window counts as seeing the open chat.

The collector reads which PROGRAM is in front (core/agents/foreground.py, a fixed app kind only). When a Claude app's window
comes to the front, the desktop index marks the chat open in that app (the newest lastFocusedAt among its sessions) as
focused at that moment: the run.info.last_focused_ts fact Your turn already reads. Every test injects a fake reader at the
one seam (FocusWatch(reader=...)); the real reader refuses to run under pytest. Synthetic fixtures only.
"""

import inspect
import json
import time
from datetime import datetime, timedelta, timezone

import agents_a2_fixtures as a2
import pytest
import wi_n_fixtures as fx

from core.agents import api, collector, foreground, hook_ingest, projections, schema
from core.agents import status_route as sr
from core.agents.adapters import claude_desktop_index as di
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts

R = fx.RUNS
END = 120  # R["your_turn"] ended its turn 120 s before fx.NOW
CLI_YT = f"{914:08x}-0000-4000-8000-{914:012x}"  # R["your_turn"]'s session id (fx.cc(14): da.run_id("claude-code", 914))
MS = lambda seconds_ago: int((fx.NOW - timedelta(seconds=seconds_ago)).timestamp() * 1000)  # noqa: E731
MSIX = r"C:\Program Files\WindowsApps\Claude_7.1.0.0_x64__abcdefghijklm\app\claude.exe"
SQUIRREL = r"C:\Users\someone\AppData\Local\AnthropicClaude\app-0.9.1\claude.exe"
ENTERPRISE = r"C:\Users\someone\AppData\Local\Claude-3p\app\claude.exe"


# --- the fixed set -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,kind", [
    (MSIX, "claude"), (MSIX.upper(), "claude"), (MSIX.replace("\\", "/"), "claude"), (SQUIRREL, "claude"),
    (ENTERPRISE, "claude-3p"),
    # Claude Code's own CLI builds are claude.exe too, but never a desktop window
    (r"C:\Users\someone\AppData\Local\Claude-Data\claude_x\claude-code\2.1.3\8ceec\claude.exe", "other"),
    (r"C:\Users\someone\AppData\Local\Claude-3p\claude-code-vm\1.0\claude.exe", "other"),
    (r"C:\Users\someone\AppData\Local\Claude-3p\claude-code\1.0\claude.exe", "other"),
    (r"C:\Users\someone\.local\bin\claude.exe", "other"),  # the CLI on PATH
    (r"C:\Program Files\WindowsApps\Claude_7.1.0.0_x64__abc\app\claude-helper.exe", "other"),
    (r"C:\Program Files\WindowsApps\Claude_7.1.0.0_x64__abc\app\claude.exe.bak", "other"),
    (r"C:\Windows\explorer.exe", "other"), (r"C:\Program Files\SomeEditor\editor.exe", "other"),
    ("", "other"), (None, "other"), (b"claude.exe", "other"), (42, "other"),
])
def test_only_the_fixed_set_names_a_claude_app(path, kind):
    assert foreground.classify(path) == kind


def test_the_reader_kinds_match_the_index_apps():
    assert set(di.FOCUS_APPS) == foreground.APPS == {foreground.APP_CLAUDE, foreground.APP_CLAUDE_3P}
    assert foreground.KINDS == {"claude", "claude-3p", "other", "none"}


def test_the_module_never_asks_for_a_window_title_or_class():
    source = inspect.getsource(foreground)
    for call in ("GetWindowText", "GetClassName", "InternalGetWindowText", "NtQueryInformationProcess",
                 "ReadProcessMemory", "EnumWindows", "PROCESS_VM_READ", "log.", "logging"):
        assert call not in source, call


@pytest.mark.skipif(not hasattr(foreground, "_user32"), reason="Windows only")
def test_the_real_reader_refuses_under_tests_and_the_watch_only_counts_it():
    with pytest.raises(RuntimeError):
        foreground.read_foreground()
    watch = foreground.FocusWatch(every=0)  # the default reader: the real one
    assert [watch.poll() for _ in range(3)] == [None, None, None]
    assert watch.stats.read_errors == 3 and watch.front is None
    built = collector.build_focus_watch({"claude.desktop-index": object()}, platform="win32")
    assert built is not None and built.reader is foreground.read_foreground


def test_the_watch_is_built_on_windows_with_the_desktop_index_only():
    reader = lambda: "other"  # noqa: E731
    assert collector.build_focus_watch({"claude.desktop-index": object()}, platform="win32", reader=reader).reader \
        is reader
    assert collector.build_focus_watch({"claude.registry": object()}, platform="win32", reader=reader) is None
    assert collector.build_focus_watch({"claude.desktop-index": object()}, platform="linux", reader=reader) is None
    assert collector.build_focus_watch({"claude.desktop-index": object()}, platform="darwin", reader=reader) is None


# --- the watch: transitions, failures, the rate bound ------------------------------------------------------------------------
class Mono:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def watch_of(answers, **kw):
    """A FocusWatch over a scripted reader (each item: a kind, None, or an exception to raise) and a fake clock. The WF
    rules (transitions, failures, the rate bound) are pinned here without the 5.2 WD dwell (dwell=0: a click back is
    handed on at the read that sees it); the dwell's own tests (the WD section below) pass dwell=foreground.DWELL_S."""
    kw.setdefault("dwell", 0.0)
    mono, answers = Mono(), list(answers)

    def reader():
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    return foreground.FocusWatch(reader, mono=mono, wall=lambda: mono.t - 1000 + WALL0, every=kw.pop("every", 1.0),
                                 **kw), mono


WALL0 = 1.7e9  # the fake wall clock: WALL0 + t, t counted from the first read (the fake monotonic clock starts at 1000)


def run(watch, mono, n, step=1.0, times=False):
    """The app kinds poll() hands on, one per read (with `times`: the (kind, at - WALL0) pairs)."""
    out = []
    for _ in range(n):
        got = watch.poll()
        out.append(None if got is None else (got[0], round(got[1] - WALL0, 6)) if times else got[0])
        mono.t += step
    return out


def test_another_program_then_claude_is_a_click_back():
    watch, mono = watch_of(["other", "claude", "claude", "claude"])
    assert run(watch, mono, 4) == [None, "claude", None, None]  # staying in front is not a new look
    assert (watch.stats.came_to_front, watch.stats.marks) == (1, 1)


def test_nothing_in_front_then_claude_is_a_click_back():
    watch, mono = watch_of(["none", "claude"])
    assert run(watch, mono, 2) == [None, "claude"]


def test_a_lone_nothing_in_front_while_claude_stays_is_no_new_look():
    """Review 4: Windows reports no foreground window for a moment while a window activates or closes."""
    watch, mono = watch_of(["claude", "none", "claude", "other", "none", "claude"])
    assert run(watch, mono, 6) == [None, None, None, None, None, "claude"]  # (other -> lone none -> claude: a look)
    assert watch.stats.brief_none == 2 and watch.stats.marks == 1


def test_nothing_in_front_three_times_in_a_row_has_left_claude():
    assert foreground.NONE_HOLD == 3
    watch, mono = watch_of(["claude", "none", "none", "claude", "none", "none", "none", "claude"])
    assert run(watch, mono, 8) == [None, None, None, None, None, None, None, "claude"]  # two: still in Claude


def test_the_mark_time_is_the_read_that_hands_it_on():
    """5.2 WD (was WF review 5's "the last read before the switch"): the mark is stamped when its wait ends, the moment
    the index then reads which chat is open; with dwell=0 that is the read that saw Claude come to the front."""
    watch, mono = watch_of(["other", "other", "claude", "claude", "other", "claude"])
    got = run(watch, mono, 6, times=True)
    assert got[2] == ("claude", 2.0)  # Claude was seen at t=2
    assert got[5] is None  # t=5: inside the gap, deferred


def test_a_deferred_mark_is_stamped_at_its_release():
    """5.2 WD (was "keeps the time of its own click"): a mark held by the rate bound is stamped when it is handed on,
    after the window stayed in front for the whole hold."""
    watch, mono = watch_of(["other", "claude", "other", "claude", "claude", "claude", "claude"])
    got = run(watch, mono, 7, times=True)
    assert got[1] == ("claude", 1.0) and got[6] == ("claude", 6.0)  # clicked back at t=3, released (and stamped) at t=6


def test_claude_already_in_front_at_start_is_not_a_new_look():
    watch, mono = watch_of(["claude", "claude", "other", "claude"])
    assert run(watch, mono, 4) == [None, None, None, "claude"]


@pytest.mark.parametrize("answers", [
    ["other", "other", "none", "other"],  # another program in front, or minimised (nothing / something else in front)
    ["claude", "other", "none", "other"],  # leaving Claude is no look
])
def test_another_program_or_a_minimised_claude_changes_nothing(answers):
    watch, mono = watch_of(answers)
    assert run(watch, mono, 4) == [None] * 4 and watch.stats.marks == 0


def test_a_failed_or_unknown_read_changes_nothing_and_only_counts():
    watch, mono = watch_of(["other", OSError("denied"), None, "C:\\some\\path.exe", 7, ValueError("x"), "other"])
    assert run(watch, mono, 7) == [None] * 7
    assert (watch.stats.read_errors, watch.stats.unknown, watch.stats.marks) == (2, 3, 0)
    assert watch.front == "other"  # a raw answer outside the fixed kinds is never held


def test_a_failed_read_between_another_program_and_claude_keeps_the_click_back():
    watch, mono = watch_of(["other", OSError("x"), None, "claude"])
    assert run(watch, mono, 4) == [None, None, None, "claude"]  # the failures never reset what was known


def test_claude_then_a_failed_read_then_claude_is_no_transition():
    watch, mono = watch_of(["claude", RuntimeError("x"), None, "claude"])
    assert run(watch, mono, 4) == [None] * 4


def test_the_reader_runs_only_when_due():
    watch, mono = watch_of(["other", "claude"])
    assert watch.poll() is None
    mono.t += 0.5
    assert watch.poll() is None and watch.stats.polls == 1  # not due: no read at all
    mono.t += 0.5
    assert watch.poll() == ("claude", 1.7e9 + 1) and watch.stats.polls == 2  # stamped at the read that saw it (t=1)


def test_the_rate_bound_defers_a_quick_click_back_and_keeps_it_while_claude_stays_in_front():
    watch, mono = watch_of(["other", "claude", "other", "claude", "claude", "claude", "claude", "claude"])
    got = run(watch, mono, 8)  # t = 0..7; the first mark at t=1, the second click back at t=3 (inside the 5 s gap)
    assert got == [None, "claude", None, None, None, None, "claude", None]  # handed on at t=6 (1 + 5), once
    assert (watch.stats.came_to_front, watch.stats.deferred, watch.stats.marks) == (2, 1, 2)


def test_a_deferred_mark_is_dropped_when_claude_is_no_longer_in_front():
    watch, mono = watch_of(["other", "claude", "other", "claude", "other", "other", "other", "claude"])
    got = run(watch, mono, 8)
    assert got == [None, "claude", None, None, None, None, None, "claude"]  # t=4: dropped; t=7: a new click back
    assert watch.stats.dropped == 1


def test_many_quick_switches_make_at_most_one_mark_per_gap():
    answers = ["other"] + ["claude", "other"] * 30
    watch, mono = watch_of(answers, every=0.25)
    got = run(watch, mono, len(answers), step=0.25)  # 15 s of alt-tabbing, a click back every 0.5 s
    assert 3 <= sum(1 for g in got if g) <= 15 / foreground.MIN_GAP_S + 1


def test_the_two_apps_are_bounded_apart():
    watch, mono = watch_of(["other", "claude-3p", "claude", "claude-3p"])
    got = run(watch, mono, 4)
    assert got == [None, "claude-3p", "claude", None]  # one app's mark never holds back the other's; the enterprise
    assert watch.stats.deferred == 1  # app again at t=3 is inside its own gap: deferred


def test_the_watch_holds_only_a_fixed_kind():
    canary = r"C:\Users\someone\CANARY-PROGRAM\canary.exe"
    reads = iter([foreground.classify(canary), foreground.classify(MSIX), canary, foreground.classify(canary)])
    watch = foreground.FocusWatch(lambda: next(reads), mono=Mono(), wall=lambda: WALL0, every=0)
    for _ in range(4):
        watch.poll()
    held = json.dumps({k: v for k, v in vars(watch).items() if k not in ("reader", "mono")}, default=vars)
    assert "CANARY" not in held and "canary" not in held and "WindowsApps" not in held
    assert watch.front in foreground.KINDS and set(watch._last_mark) <= foreground.APPS
    assert all(isinstance(v, (int, float, type(None))) for k, v in vars(watch).items()
               if k not in ("reader", "mono", "wall", "front", "stats", "_last_mark", "_pending"))


# --- the desktop index: the open chat gets the mark ----------------------------------------------------------------------------
class Clock:
    def __init__(self, now=fx.NOW):
        self.now = now

    def __call__(self):
        return self.now


def write_3p(base, n, cli, **kw):
    folder = base / "claude-code-sessions" / "acct-0002" / "org-0002"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{a2.desktop_id(n)}.json"
    path.write_text(json.dumps(a2.desktop_doc(n, cli, **kw)), encoding="utf-8")
    return path


def index(tmp_path, clock=None, three_p=False):
    roots = [di.IndexRoot("3p:code-tab", tmp_path / "c3p", "code-tab", "claude-code", instance="enterprise"),
             di.IndexRoot("lab:code-tab", tmp_path / "lab", "code-tab", "claude-code", instance="enterprise")] \
        if three_p else []
    return di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", Salt.fixed(), clock=clock or Clock(),
                                        wall=lambda: time.time() + 10, extra_roots=roots)


def cli(n):
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def infos(store):
    return [e for e in store.iter_events() if e["type"] == "run.info"]


def focus_of(store, n):
    events = [e for e in infos(store) if e["data"]["desktop_id"] == a2.desktop_id(n)]
    return projections.current_status(list(store.iter_events()), fx.NOW)[events[-1]["run_id"]].last_focused


def test_a_click_back_marks_the_newest_focused_chat_of_that_app_now(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(600))  # the open chat: switched to last
    a2.write_desktop(tmp_path / "cdata", 3, cli(3))  # never focused
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        before = len(infos(s))
        assert ad.focus_now("claude") is True
        ingest_once(ad, s)
        fresh = infos(s)[before:]
        assert [e["data"]["desktop_id"] for e in fresh] == [a2.desktop_id(2)]  # one event, for the open chat only
        assert fresh[0]["data"]["last_focused_ts"] == to_ts(fx.NOW)
        schema.validate_event(fresh[0])
        assert focus_of(s, 2) == to_ts(fx.NOW) and focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=900))
        ingest_once(ad, s)
        assert len(infos(s)) == before + 1  # nothing more without a new click back
        assert list(ad.poll(s.get_cursor)) == []  # not even a cursor-only batch: the stored state already holds the mark
    assert (ad.stats.focus_requests, ad.stats.focus_marks, ad.stats.focus_no_chat) == (1, 1, 0)


def test_the_newest_chat_is_judged_on_the_file_at_the_poll_after_the_click(tmp_path):
    """The user switched chats inside the app just before clicking away: the poll after the click reads the file again."""
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(600))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(30))  # switched to chat 2
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 2) == to_ts(fx.NOW) and focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=600))


def test_no_session_with_a_focus_marks_nothing(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        before = len(infos(s))
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert len(infos(s)) == before and ad.stats.focus_no_chat == 1 and ad.stats.focus_marks == 0


@pytest.mark.parametrize("app", ["other", "none", "", None, "Claude", "claude.exe"])
def test_anything_but_an_app_kind_is_ignored(tmp_path, app):
    ad = index(tmp_path)
    assert ad.focus_now(app) is False and ad.stats.focus_requests == 0 and ad._pending == {}


H = 3600


def test_two_apps_only_the_app_that_came_to_the_front_and_only_its_newest_chat(tmp_path):
    ad = index(tmp_path, three_p=True)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(8 * H))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(800))  # the main app's open chat
    write_3p(tmp_path / "c3p", 3, cli(3), lastFocusedAt=MS(7 * H))  # the enterprise app's open chat (newer than 1)
    write_3p(tmp_path / "c3p", 4, cli(4), lastFocusedAt=MS(9 * H))
    write_3p(tmp_path / "lab", 5, cli(5), lastFocusedAt=MS(6.5 * H))  # the second install: never the enterprise app's
    clock = ad.clock
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        clock.now = fx.NOW + timedelta(seconds=1)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 2) == to_ts(clock.now)  # the main app's newest
        assert focus_of(s, 3) == to_ts(fx.NOW - timedelta(seconds=7 * H))
        assert focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=8 * H))
        clock.now = fx.NOW + timedelta(seconds=40)
        ad.focus_now("claude-3p")
        ingest_once(ad, s)
        assert focus_of(s, 3) == to_ts(clock.now) and focus_of(s, 4) == to_ts(fx.NOW - timedelta(seconds=9 * H))
        assert focus_of(s, 5) == to_ts(fx.NOW - timedelta(seconds=6.5 * H))  # lab's newer chat is another install
        assert focus_of(s, 2) == to_ts(fx.NOW + timedelta(seconds=1))  # untouched by the other app's click back
    assert ad.stats.focus_marks == 2


@pytest.mark.parametrize("recent", [
    {"lastFocusedAt": MS(100)}, {"last": MS(5 * H)}, {"lastFocusedAt": MS(6 * H)}])
def test_a_click_into_claude_exe_while_the_enterprise_install_was_recently_used_marks_nothing(tmp_path, recent):
    """Review 1: the two installs share one claude.exe, so the window in front may be the enterprise one."""
    ad = index(tmp_path, three_p=True)
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(800))
    write_3p(tmp_path / "c3p", 3, cli(3), **recent)
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 2) == to_ts(fx.NOW - timedelta(seconds=800))
    assert ad.stats.focus_ambiguous == 1 and ad.stats.focus_marks == 0


def test_the_main_app_click_back_never_marks_an_enterprise_chat_even_a_newer_one(tmp_path):
    ad = index(tmp_path, three_p=True)
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(8 * H))
    write_3p(tmp_path / "c3p", 3, cli(3), lastFocusedAt=MS(7 * H))  # newer, but older than the shared-binary window
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 2) == to_ts(fx.NOW) and focus_of(s, 3) == to_ts(fx.NOW - timedelta(seconds=7 * H))


def test_enterprise_use_older_than_the_window_leaves_the_rule_on(tmp_path):
    assert di.SHARED_RECENT_S == 6 * H
    ad = index(tmp_path, three_p=True)
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(800))
    write_3p(tmp_path / "c3p", 3, cli(3), lastFocusedAt=MS(6 * H + 1), last=MS(7 * H))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 2) == to_ts(fx.NOW)
    assert ad.stats.focus_ambiguous == 0


def test_an_archived_chat_is_never_the_open_one(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(60), archived=True)
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW) and focus_of(s, 2) == to_ts(fx.NOW - timedelta(seconds=60))


def test_a_chat_made_after_the_last_switch_makes_the_open_chat_unknown(tmp_path):
    """Review 3: the app writes lastFocusedAt only on a switch, so a newer chat may be the one on screen."""
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), createdAt=MS(300))  # made after the switch into chat 1
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=900))
    assert ad.stats.focus_uncertain == 1 and ad.stats.focus_marks == 0


def test_a_side_session_made_after_the_last_switch_does_not_hide_the_open_chat(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), createdAt=MS(300), spawned_from=1)  # started by chat 1
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW)


def test_the_mark_uses_the_time_it_was_given_and_refuses_a_future_one(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        assert ad.focus_now("claude", fx.NOW.timestamp() + di.FOCUS_AHEAD_S + 1) is False
        assert ad.focus_now("claude", float("nan")) is False and ad.focus_now("claude", "now") is False
        assert ad.focus_now("claude", (fx.NOW - timedelta(seconds=7)).timestamp()) is True
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=7))
    assert ad.stats.focus_requests == 1


def test_the_enterprise_mark_reloads_its_roots_at_once(tmp_path):
    """The enterprise roots are cached for 30 s; a click back into that app reads them again at the next poll."""
    ad = index(tmp_path, three_p=True)
    write_3p(tmp_path / "c3p", 3, cli(3), lastFocusedAt=MS(800))
    write_3p(tmp_path / "c3p", 4, cli(4), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        write_3p(tmp_path / "c3p", 4, cli(4), lastFocusedAt=MS(20))  # switched to chat 4 inside the enterprise app
        ad.focus_now("claude-3p")
        ingest_once(ad, s)
        assert focus_of(s, 4) == to_ts(fx.NOW) and focus_of(s, 3) == to_ts(fx.NOW - timedelta(seconds=800))


def test_a_mark_not_resolved_within_a_minute_is_dropped(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        before = len(infos(s))
        ad.focus_now("claude")
        ad.clock.now = fx.NOW + timedelta(seconds=di.MARK_MAX_AGE_S + 1)
        ingest_once(ad, s)
        assert len(infos(s)) == before and ad.stats.focus_expired == 1 and ad._pending == {}
        ad.focus_now("claude")  # (exactly at the limit it is still kept)
        ad.clock.now += timedelta(seconds=di.MARK_MAX_AGE_S)
        ingest_once(ad, s)
        assert ad.stats.focus_marks == 1


def test_a_request_expires_on_when_it_was_asked_not_on_its_click_time(tmp_path):
    """Fix round 1: a click time two minutes back (the watch's last read before a long run of failed reads) still marks
    when the index resolves it at once."""
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        assert ad.focus_now("claude", (fx.NOW - timedelta(seconds=120)).timestamp())
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW - timedelta(seconds=120)) and ad.stats.focus_expired == 0


def test_a_later_click_moves_the_mark_on_and_an_earlier_mark_never_moves_it_back(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        ad.clock.now = fx.NOW + timedelta(seconds=30)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert focus_of(s, 1) == to_ts(fx.NOW + timedelta(seconds=30))
        ad._load_marks({a2.desktop_id(1): to_ts(fx.NOW)})  # an older persisted mark
        assert ad._marks[a2.desktop_id(1)] == to_ts(fx.NOW + timedelta(seconds=30))
        ad.clock.now = fx.NOW + timedelta(seconds=10)  # a request older than the mark (the clock stepped back)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert ad._marks[a2.desktop_id(1)] == to_ts(fx.NOW + timedelta(seconds=30))


def test_the_mark_is_dropped_once_the_file_catches_up(tmp_path):
    ad = index(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        assert s.get_cursor(ad.state_id).extra["focus"] == {a2.desktop_id(1): to_ts(fx.NOW)}
        a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(-10))  # the user switched into it later
        ingest_once(ad, s)
        assert "focus" not in s.get_cursor(ad.state_id).extra and ad._marks == {}
        assert infos(s)[-1]["data"]["last_focused_ts"] == to_ts(fx.NOW + timedelta(seconds=10))


def test_a_mark_for_a_session_no_longer_on_disk_is_dropped(tmp_path):
    ad = index(tmp_path)
    path = a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(950))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        path.unlink()
        ingest_once(ad, s)
        assert ad._marks == {} and "focus" not in s.get_cursor(ad.state_id).extra


def test_a_file_that_fails_to_load_for_a_poll_keeps_its_mark(tmp_path):
    """Review 7: only a session gone from disk loses its mark, not one that could not be read this time."""
    ad = index(tmp_path)
    path = a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(":memory:", Salt.fixed()) as s:
        ingest_once(ad, s)
        ad.focus_now("claude")
        ingest_once(ad, s)
        path.write_text("{not json", encoding="utf-8")
        ingest_once(ad, s)
        assert ad._marks == {a2.desktop_id(1): to_ts(fx.NOW)} and ad.stats.malformed == 1
        assert s.get_cursor(ad.state_id).extra["focus"] == {a2.desktop_id(1): to_ts(fx.NOW)}


def test_a_restart_keeps_the_mark_and_emits_nothing_twice(tmp_path):
    path = tmp_path / "events.sqlite3"
    a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900))
    with Store(path, Salt.fixed()) as s:
        first = index(tmp_path)
        ingest_once(first, s)
        first.focus_now("claude")
        ingest_once(first, s)
        count = len(infos(s))
    with Store(path, Salt.fixed()) as s:
        again = index(tmp_path)  # a restarted collector: nothing in memory
        ingest_once(again, s)
        assert len(infos(s)) == count  # the persisted change key already holds the mark: no spurious re-emit
        a2.write_desktop(tmp_path / "cdata", 1, cli(1), lastFocusedAt=MS(900), completedTurns=9)  # another change
        ingest_once(again, s)
        assert infos(s)[-1]["data"]["last_focused_ts"] == to_ts(fx.NOW)  # the new run.info still carries the mark
        # the refold (a fresh tracker over the stored events) keeps the fact
        assert projections.current_status(list(s.iter_events()), fx.NOW)[infos(s)[-1]["run_id"]].last_focused == \
            to_ts(fx.NOW)


@pytest.mark.parametrize("planted", [
    {"local_bad": "2026-11-22T09:00:00.000Z"},
    {a2.desktop_id(1): "yesterday"},
    {a2.desktop_id(1): 1763800000000},
    {a2.desktop_id(1): to_ts(fx.NOW + timedelta(seconds=di.FOCUS_AHEAD_S + 1))},
])
def test_a_planted_or_far_future_persisted_mark_is_dropped_and_counted(tmp_path, planted):
    ad = index(tmp_path)
    ad._load_marks(planted)
    assert ad._marks == {} and ad.stats.bad_marks == 1


def test_a_persisted_mark_exactly_at_the_ahead_limit_is_kept(tmp_path):
    ad = index(tmp_path)
    ts = to_ts(fx.NOW + timedelta(seconds=di.FOCUS_AHEAD_S))
    ad._load_marks({a2.desktop_id(1): ts})
    assert ad._marks == {a2.desktop_id(1): ts} and ad.stats.bad_marks == 0


def test_the_counts_are_served_as_numbers_only(tmp_path):
    ad = index(tmp_path)
    counts = ad.stats.as_counts()
    for key in ("focus_requests", "focus_marks", "focus_no_chat", "focus_expired", "bad_marks"):
        assert counts[key] == 0
    assert all(isinstance(v, int) for v in foreground.FocusStats().as_counts().values())


# --- end to end: the collector, the page and the status route --------------------------------------------------------------
def view_of(store):
    return api.AgentsView(store.path, clock=lambda: fx.NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: fx.settings(), catch_up_runner=api.run_inline,
                          shadow_runner=api.run_inline)


def made_with_index(tmp_path, store, focus_s=600, answers=("other",), clock=None):
    """A collector over the wi-n mixed store plus a desktop entry for R["your_turn"] (last focused `focus_s` before NOW,
    before its turn end) and a FocusWatch over scripted answers (a kind, None, an exception to raise, or a function
    called at that read for its kind). Each read is one second after the one before (the watch's fake monotonic clock,
    foreground.POLL_S), so the real foreground.DWELL_S applies. Its loop is run until the answers are used up."""
    ad = index(tmp_path, clock=clock)
    a2.write_desktop(tmp_path / "cdata", 1, CLI_YT, lastFocusedAt=MS(focus_s), last=MS(3000))
    made = collector.Collector(store, {"claude.desktop-index": ad}, settings=fx.settings())
    made._store_batch(hook_ingest._Batch(fx.adapter_events()))
    collector.store_launch_events(made, fx.launch_events())
    answers, mono = list(answers), Mono()

    def reader():
        answer = answers.pop(0)
        if not answers:
            made.stop.set()  # the loop finishes this pass (the index poll included), then stops
        mono.t += foreground.POLL_S  # the next read is a poll later
        if isinstance(answer, BaseException):
            raise answer
        return answer() if callable(answer) else answer
    made.focus = foreground.FocusWatch(reader, every=0, mono=mono, wall=lambda: ad.clock().timestamp())
    return made, ad


LOOK = ("claude",) * (int(foreground.DWELL_S / foreground.POLL_S) + 1)  # 5.2 WD: Claude in front for the whole dwell


def served(made, store):
    parts = sr.collector_counts(made, made.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
    page = {t["run_id"] for t in api.attention(view_of(store), "full", fx.NOW)["your_turn"]}
    ranked = sr.ranked_rows(parts, [])
    service = sr.StatusService(store_path=None, launcher=lambda: None, counts=lambda: parts,
                               wall=lambda: fx.NOW.timestamp())
    answer = service.answer([], listing=True)
    listed = {run_id: answer["agents"][i]["status"] for i, (run_id, _row) in enumerate(ranked)}
    return page, listed, answer


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def test_the_desktop_entry_lands_on_the_listed_run():
    assert schema.make_run_id("claude-code", CLI_YT) == R["your_turn"]


def test_without_a_click_back_the_row_stays_on_the_page_and_in_the_list(tmp_path, store):
    made, _ad = made_with_index(tmp_path, store, answers=("other", "other", "other"))
    made.run()
    page, listed, _answer = served(made, store)
    assert R["your_turn"] in page and listed[R["your_turn"]] == "your_turn"


def test_a_click_back_drops_the_row_from_the_page(tmp_path, store):
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    made.run()
    page, _listed, _answer = served(made, store)
    assert R["your_turn"] not in page and ad.stats.focus_marks == 1
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW)


def test_the_collector_passes_the_watch_time_on(tmp_path, store):
    """The mark is the watch's time (5.2 WD: the read that ended the dwell), not the index's own clock."""
    made, _ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    made.focus.wall = lambda: (fx.NOW - timedelta(seconds=50)).timestamp()
    made.run()
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW - timedelta(seconds=50))


def test_a_click_back_drops_the_row_from_the_list_json(tmp_path, store):
    made, _ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    made.run()
    _page, listed, answer = served(made, store)
    assert listed[R["your_turn"]] == "idle"  # still listed, as an idle run, not "your turn"
    assert answer["counts"]["your_turn"] == sum(1 for status in listed.values() if status == "your_turn")
    # (5.2 CM: `capabilities` names the desk's "focus" command, a fixed word, never the window-focus time: left out)
    text = json.dumps({k: v for k, v in answer.items() if k != "capabilities"})
    assert "focus" not in text and to_ts(fx.NOW) not in json.dumps(answer)


def test_a_turn_that_ends_while_claude_is_in_front_stays_listed_until_the_next_click_back(tmp_path, store):
    """Claude came to the front 300 s ago (a mark then); the turn ended 120 s ago while it stayed in front: listed. The
    user clicks away and back: seen."""
    clock = Clock(fx.NOW - timedelta(seconds=300))
    made, ad = made_with_index(tmp_path, store, focus_s=900, answers=("other", *LOOK), clock=clock)
    made.run()
    page, listed, _answer = served(made, store)
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW - timedelta(seconds=300))
    assert R["your_turn"] in page and listed[R["your_turn"]] == "your_turn"
    clock.now = fx.NOW
    answers = ["claude", "claude", "other", *LOOK]

    def reader():
        answer = answers.pop(0)
        if not answers:
            made.stop.set()
        made.focus.mono.t += foreground.POLL_S
        return answer
    made.stop.clear()
    made.focus.reader = reader
    made.focus.min_gap = 0  # (the rate bound is pinned on its own)
    made.run()
    page, listed, _answer = served(made, store)
    assert R["your_turn"] not in page and listed[R["your_turn"]] == "idle"


def test_a_failing_reader_changes_nothing_and_logs_nothing(tmp_path, store, caplog):
    made, ad = made_with_index(tmp_path, store, answers=("other", "claude"))

    def broken():
        made.stop.set()
        raise OSError("access denied")
    made.focus.reader = broken
    with caplog.at_level("DEBUG", logger="core.agents"):
        made.run()
    page, listed, _answer = served(made, store)
    assert R["your_turn"] in page and listed[R["your_turn"]] == "your_turn"
    assert made.focus.stats.read_errors == 1 and ad.stats.focus_requests == 0
    assert not [r for r in caplog.records if "focus" in r.getMessage()]
    made._refresh_snapshot()  # (the loop's next refresh)
    assert made.health()["focus"]["read_errors"] == 1  # a counter, in the health snapshot


def test_an_error_in_the_index_mark_never_stops_the_loop(tmp_path, store, monkeypatch):
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK, "claude"))
    calls = []

    def broken(*args):
        calls.append(args)
        raise ValueError("x")  # any error, not only one kind
    monkeypatch.setattr(ad, "focus_now", broken)
    made.run()  # returns: the stop was reached
    page, _listed, _answer = served(made, store)
    assert len(calls) == 1 and calls[0][0] == "claude"  # the fake's own error was raised (not one from a wrong call)
    assert made.focus.stats.polls == 2 + len(LOOK)  # a later pass ran after the error (the loop went on)
    assert R["your_turn"] in page and made.sources["claude.desktop-index"].errors == 0


def test_a_failing_index_is_not_polled_faster_by_clicks(tmp_path, store):
    """Fix round 2: while the index failed within FOCUS_ERROR_HOLD_S, a click back leaves its cadence alone."""
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    state = made.sources["claude.desktop-index"]
    state.last_error = made.clock()  # it failed just now
    made.run()
    assert ad.stats.focus_requests == 1 and state.polls == 1  # only the first pass's regular poll: no early one
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused != to_ts(fx.NOW)


def test_a_real_index_failure_holds_the_early_poll(tmp_path, store, monkeypatch):
    """The collector remembers a failed index poll on its own (not only a planted last_error)."""
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    real, calls = ad.poll, []

    def fails_first(*args, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk")
        return real(*args, **kw)
    monkeypatch.setattr(ad, "poll", fails_first)
    made.run()
    state = made.sources["claude.desktop-index"]
    assert state.errors == 1 and state.last_error is not None and len(calls) == 1  # no early poll after the click
    assert ad.stats.focus_requests == 1


def test_an_old_index_failure_no_longer_holds_the_early_poll(tmp_path, store):
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    state = made.sources["claude.desktop-index"]
    state.last_error = made.clock() - collector.FOCUS_ERROR_HOLD_S - 1
    made.run()
    assert state.polls == 2 and made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW)


def test_the_health_snapshot_shows_what_the_index_did_with_the_clicks(tmp_path, store):
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    made.run()
    ad.stats.focus_ambiguous, ad.stats.focus_uncertain = 2, 3
    made._refresh_snapshot()
    counts = made.health()["focus"]
    assert (counts["index.focus_marks"], counts["index.focus_ambiguous"], counts["index.focus_uncertain"]) == (1, 2, 3)
    assert counts["marks"] == 1 and all(isinstance(v, int) for v in counts.values())


def test_no_watch_without_the_desktop_index(tmp_path, store):
    made = collector.Collector(store, {}, settings=fx.settings())
    made.focus = foreground.FocusWatch(lambda: "claude", every=0)
    made._poll_focus()  # nothing to mark: no error
    assert made.focus.stats.polls == 1


def test_the_rebuild_and_a_fresh_collector_keep_the_focus_fact(tmp_path, store):
    made, _ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    made.run()
    made.rebuild()
    again = collector.Collector(store, {}, settings=fx.settings())
    again.rebuild()
    for c in (made, again):
        assert c.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW)
        parts = sr.collector_counts(c, c.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
        assert dict(sr.ranked_rows(parts, []))[R["your_turn"]]["status"] == "idle"


def test_main_builds_the_watch_through_the_factory():
    assert "collector.focus = build_focus_watch(adapters)" in inspect.getsource(collector._main)


# --- 5.2 WD (docs/briefs/s5-2-wd-focus-dwell.md): a passing glance at a chat doesn't mark it seen ----------------------------
def dwell_watch(answers, **kw):
    """watch_of with the real dwell (reads one POLL_S apart unless `every` says otherwise)."""
    return watch_of(answers, dwell=foreground.DWELL_S, **kw)


def test_the_dwell_is_a_few_seconds_between_a_poll_and_the_rate_bound():
    assert foreground.POLL_S < foreground.DWELL_S < foreground.MIN_GAP_S
    assert foreground.FocusWatch(lambda: "other").dwell == foreground.DWELL_S  # on by default (the collector's watch)


def test_a_window_that_stays_in_front_past_the_dwell_is_marked_once_at_its_end():
    watch, mono = dwell_watch(["other"] + ["claude"] * 7)  # Claude comes to the front at t=1 and stays
    got = run(watch, mono, 8, times=True)
    assert got == [None, None, None, None, ("claude", 4.0), None, None, None]  # t = 1 + DWELL_S, stamped then
    assert (watch.stats.came_to_front, watch.stats.marks, watch.stats.dropped, watch.stats.unsure) == (1, 1, 0, 0)


def test_nothing_is_marked_before_the_dwell_is_over():
    watch, mono = dwell_watch(["other", "claude", "claude", "claude"])  # t=3: two seconds in front, the dwell not over
    assert run(watch, mono, 4) == [None] * 4 and watch.stats.marks == 0 and watch._pending == {"claude": 1004.0}


@pytest.mark.parametrize("away", ["other", "claude-3p"])
def test_the_window_leaving_the_front_inside_the_dwell_marks_nothing(away):
    """The window leaves at T+1 s (to another program or the other Claude app): dropped at once, never handed on."""
    watch, mono = dwell_watch(["other", "claude", away, away, away, away, away])
    assert "claude" not in run(watch, mono, 7)
    assert watch.stats.dropped == 1 and watch._pending.get("claude") is None


def test_nothing_in_front_for_long_inside_the_dwell_marks_nothing():
    """The first lone "none" already drops the wait (it cannot show the window stayed); the third leaves Claude."""
    watch, mono = dwell_watch(["other", "claude", "none", "none", "none", "claude", "claude", "claude", "claude"])
    got = run(watch, mono, 9, times=True)
    assert [g for g in got if g] == [("claude", 8.0)]  # t=5: a new click back, a new dwell
    assert (watch.stats.unsure, watch.stats.brief_none, watch.stats.came_to_front) == (1, 2, 2)


def test_coming_back_after_leaving_inside_the_dwell_starts_a_new_dwell():
    watch, mono = dwell_watch(["other", "claude", "other", "claude", "claude", "claude", "claude", "claude"])
    got = run(watch, mono, 8, times=True)  # the first look is cut short at t=2; the second starts at t=3
    assert [g for g in got if g] == [("claude", 6.0)] and watch.stats.came_to_front == 2


@pytest.mark.parametrize("unsure", [OSError("denied"), None, "C:\\some\\path.exe", "none"],
                         ids=["raises", "unknown", "outside the kinds", "a lone none"])
def test_a_read_that_tells_nothing_inside_the_dwell_marks_nothing(unsure):
    watch, mono = dwell_watch(["other", "claude", unsure, "claude", "claude", "claude", "claude"])
    assert run(watch, mono, 7) == [None] * 7  # Claude -> unknown -> Claude is no new click back either
    assert watch.stats.unsure == 1 and watch.stats.marks == 0 and watch.front == "claude"


def test_a_read_that_tells_nothing_outside_any_wait_counts_nothing_as_unsure():
    watch, mono = dwell_watch(["other", OSError("x"), None, "claude", "claude", "claude", "claude"])
    assert run(watch, mono, 7)[-1] == "claude" and watch.stats.unsure == 0  # no wait was running: nothing to drop


def test_the_rate_bound_still_holds_with_the_dwell():
    """Reads every 0.5 s: marked at T+3; away and back 1 s later; the next mark waits for MIN_GAP_S after the first."""
    answers = ["other"] + ["claude"] * 7 + ["other", "claude"] + ["claude"] * 12
    watch, mono = dwell_watch(answers, every=0.5)
    got = run(watch, mono, len(answers), step=0.5, times=True)  # t = 0, 0.5, ...; Claude in front from t=0.5
    assert [g for g in got if g] == [("claude", 3.5), ("claude", 8.5)]  # 0.5 + 3, then 3.5 + 5 (not 4.5 + 3)
    assert watch.stats.deferred == 1


def test_a_click_back_soon_after_a_mark_still_waits_its_full_dwell():
    """Marked at t=4; back at t=7 (the gap ends at t=9, before 7 + DWELL_S): the full dwell still applies (t=10)."""
    watch, mono = dwell_watch(["other"] + ["claude"] * 4 + ["other", "other"] + ["claude"] * 5)
    got = run(watch, mono, 12, times=True)
    assert [g for g in got if g] == [("claude", 4.0), ("claude", 10.0)] and watch.stats.deferred == 0


def test_rapid_switching_with_the_dwell_marks_nothing():
    answers = ["other"] + ["claude", "other"] * 30
    watch, mono = dwell_watch(answers, every=0.25)
    assert not any(run(watch, mono, len(answers), step=0.25))  # 15 s of alt-tabbing: never 3 s in front
    assert watch.stats.came_to_front == 30 and watch.stats.dropped == 30


def test_the_two_apps_wait_apart_and_hold_only_kinds_and_times():
    watch, mono = dwell_watch(["other", "claude-3p", "claude-3p", "claude", "claude", "claude", "claude", "claude"])
    got = run(watch, mono, 4)
    assert got == [None] * 4 and watch._pending == {"claude": 1006.0}  # the enterprise wait was dropped at t=3
    assert run(watch, mono, 4)[-2] == "claude"  # t=6: 3 + DWELL_S
    assert watch.stats.dropped == 1 and watch._last_mark == {"claude": 1006.0}


# --- WD end to end: the reported shape (a fake reader, synthetic desktop files, the real index and collector) -----------------
T_LOOK = 30  # Claude comes to the front T_LOOK s before fx.NOW (after R["your_turn"]'s turn ended, END s before NOW)


def moving_wall(made):
    """The watch's wall clock: NOW - T_LOOK at the read that sees Claude come to the front (the second read), then one
    second per read (the reader moves the watch's fake monotonic clock on by POLL_S before each read returns)."""
    start = made.focus.mono()
    made.focus.wall = lambda: (fx.NOW - timedelta(seconds=T_LOOK + 1)
                               + timedelta(seconds=made.focus.mono() - start - foreground.POLL_S)).timestamp()


def at_look(seconds):
    return to_ts(fx.NOW - timedelta(seconds=T_LOOK - seconds))


@pytest.mark.parametrize("switch_s,answers_before", [(0.4, 2), (2.4, 3)], ids=["the report: B at T+0.4", "B at T+2.4"])
def test_the_reported_shape_a_passing_chat_is_not_marked_and_the_chat_switched_to_is_marked_once(
        tmp_path, store, switch_s, answers_before):
    """1. another program in front; 2. at T a Claude window comes to the front with chat A (R["your_turn"]) newest;
    3. at T+0.4 s the app has switched to chat B (B's lastFocusedAt = T+0.4); 4. A is not marked, B is marked once.
    The same with a slower switch (T+2.4: still inside DWELL_S; the reads are fixed here, not derived from DWELL_S)."""
    requests_before_switch = []

    def switch_to_b():
        requests_before_switch.append(ad.stats.focus_requests)  # (an assert here would be swallowed as a failed read)
        a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(T_LOOK - switch_s), last=MS(2000))
        return "claude"
    answers = ("other",) + ("claude",) * (answers_before - 1) + (switch_to_b,) + ("claude",) * (4 - answers_before)
    made, ad = made_with_index(tmp_path, store, answers=answers)  # reads at T-1 .. T+3: the window stays in front
    a2.write_desktop(tmp_path / "cdata", 2, cli(2), lastFocusedAt=MS(900), last=MS(2000))  # A (600 s ago) is newest
    moving_wall(made)
    made.run()
    assert requests_before_switch == [0]  # nothing asked while A was the open chat (before WD: A was marked at T)
    page, listed, _answer = served(made, store)
    assert R["your_turn"] in page and listed[R["your_turn"]] == "your_turn"  # A's waiting turn is still shown
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == to_ts(fx.NOW - timedelta(seconds=600))
    b_focus = [e["data"].get("last_focused_ts") for e in infos(store) if e["data"]["desktop_id"] == a2.desktop_id(2)]
    assert b_focus[-1] == at_look(foreground.DWELL_S)  # B: marked at the dwell's end (T+3), after its own T+0.4
    assert b_focus.count(at_look(foreground.DWELL_S)) == 1  # once
    assert ad._marks == {a2.desktop_id(2): at_look(foreground.DWELL_S)}  # and nothing for A
    assert (ad.stats.focus_requests, ad.stats.focus_marks, made.focus.stats.marks) == (1, 1, 1)


def test_end_to_end_a_window_that_stays_marks_the_open_chat_at_the_end_of_the_dwell(tmp_path, store):
    made, ad = made_with_index(tmp_path, store, answers=("other", *LOOK))
    moving_wall(made)
    made.run()
    page, _listed, _answer = served(made, store)
    assert R["your_turn"] not in page  # a real look: seen
    assert made.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == at_look(foreground.DWELL_S)
    assert ad.stats.focus_requests == 1


@pytest.mark.parametrize("answers", [
    ("other", "claude", "other", "other", "other", "other"),  # the window leaves the front at T+1 s
    ("other", "claude", OSError("denied"), "claude", "claude", "claude"),  # a read fails inside the dwell
], ids=["left at T+1", "failed read"])
def test_end_to_end_a_cut_short_dwell_marks_nothing(tmp_path, store, answers):
    made, ad = made_with_index(tmp_path, store, answers=answers)
    made.run()
    page, listed, _answer = served(made, store)
    assert R["your_turn"] in page and listed[R["your_turn"]] == "your_turn"
    assert ad.stats.focus_requests == 0 and made.focus.stats.marks == 0
