"""5.3 FX1 items 4 and 5 (docs/briefs/s5-3-fx1.md), the backend side.

4. While the loop state file can't be read, every loop start is refused (5.2 DF-A); now the loops list says so too:
   `state_note` is the wiring's one sentence (STATE_UNREADABLE_LINE; the refusal is that line plus "Nothing was
   started."), null while the file reads. The route relays it only as a short non-empty string or null.
5. Hiding a run from its row reuses the one hide call (core/agents/hidden_runs.py); the frontend tests cover the row.

Temp folders and the loop harness only: never a real state file.
"""
from __future__ import annotations

import pytest

from core.agents import api, launcher
from core.agents import loop_wiring as W
from loop_wiring_harness import LH
from test_agents_api import signed
from test_loop_routes_c5b import routed  # noqa: F401 - the fixture (server.py -> collector -> the wiring)
from tools import demo_loops

pytestmark = pytest.mark.timeout(240)


def _damaged(tmp_path) -> LH:
    """A harness whose launcher restarted over a state file that exists but can't be read."""
    h = LH(tmp_path / "h")
    h.launcher.close()
    h.launcher._state_path().write_bytes(b"{")
    return LH(tmp_path / "h", jobs=h.jobs, clock=h.clock)


# --- item 4: the health line ------------------------------------------------------------------------------------------
def test_the_refusal_is_the_health_line_plus_nothing_was_started():
    assert W.STATE_UNREADABLE == W.STATE_UNREADABLE_LINE + " Nothing was started."
    assert W.STATE_UNREADABLE_LINE.startswith(f"The dashboard's loop state file ({launcher.STATE_FILE}) could not be "
                                              "read, so no loop can start")
    assert len(W.STATE_UNREADABLE_LINE) <= api.LOOP_STATE_NOTE_MAX


def test_the_list_carries_the_line_while_the_state_file_cant_be_read(tmp_path):
    h2 = _damaged(tmp_path)
    try:
        assert h2.launcher.state_unreadable is True
        for privacy in ("off", "semi", "full"):
            assert h2.wiring.list_rows(privacy)["state_note"] == W.STATE_UNREADABLE_LINE
    finally:
        h2.launcher.close()


def test_the_list_has_no_line_while_the_state_file_reads(tmp_path):
    h = LH(tmp_path / "h")
    try:
        assert h.wiring.list_rows("semi") == {"ok": True, "loops": [], "state_note": None}
    finally:
        h.launcher.close()


def test_the_route_relays_the_line_and_null(routed):  # noqa: F811
    h, client = routed
    assert signed(client, "GET", "/api/agents/loops?privacy=off").json() == {"loops": [], "state_note": None}
    h.launcher.state_unreadable = True  # (as _load_state sets it)
    got = signed(client, "GET", "/api/agents/loops?privacy=off")
    assert got.status_code == 200 and got.verified
    assert got.json() == {"loops": [], "state_note": W.STATE_UNREADABLE_LINE}


@pytest.mark.parametrize("note", ["", 7, ["x"], "x" * (api.LOOP_STATE_NOTE_MAX + 1)])
def test_a_state_note_of_the_wrong_shape_is_refused_not_relayed(routed, note):  # noqa: F811
    h, client = routed
    h.wiring.list_rows = lambda privacy: {"ok": True, "loops": [], "state_note": note}
    assert signed(client, "GET", "/api/agents/loops?privacy=off").status_code == 502


def test_the_demo_says_the_line_after_its_switch_until_a_reset():
    demo = demo_loops.DemoLoops()
    assert demo.list()["state_note"] is None
    demo.show_state_unreadable()
    assert demo.list()["state_note"] == W.STATE_UNREADABLE_LINE
    assert {r["problem"] for r in demo.options()["repos"][:-1]} == {W.STATE_UNREADABLE}  # (the last: the broken repo)
    demo.reset()
    assert {r["problem"] for r in demo.options()["repos"][:-1]} == {None}
    assert demo.list()["state_note"] is None
