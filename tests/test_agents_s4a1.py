"""Stage 4 A1 (docs/briefs/s4-a1-hello.md): removing a launch repo or tightening a limit needs Windows Hello too (the
user's decision, 2026-11-22). Each Hello save re-signs the approved doc as the new settings, so a same-user program that
hand-edits agents-launch.json back to an older, wider approval is refused at prepare and flagged at load. Turning launch
requests off stays instant (the emergency off switch). The real launcher over temp git repos, B7's fakes, B1's real
Presence with its fixed test keys, temp LOCALAPPDATA only."""
import json

import pytest

from core.agents import launcher
from tests.test_agents_b7 import MALLORY, H, _temp_home, restart  # noqa: F401 (_temp_home: the autouse fixture)
from tests.test_agents_b8a import hello_change, limits

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall


def remove(h: H) -> dict:
    return {"repo_remove": {"id": h.repo_id}}


def hand_edit(h: H, **fields) -> None:
    """What a same-user program can do: rewrite the settings file, keeping the stored approval as it is."""
    doc = json.loads(h.settings_path.read_text())
    doc.update(fields)
    h.settings_path.write_text(json.dumps(doc))


def approved_doc(h: H) -> dict:
    return launcher.load_settings(h.settings_path).approved.doc


def test_an_approved_removal_re_signs_so_restoring_the_repo_by_hand_is_refused_at_prepare_and_flagged_at_load(tmp_path):
    h = H(tmp_path)
    wide = json.loads(h.settings_path.read_text())["repos"]
    assert h.change(remove(h))[0] == 200
    assert approved_doc(h)["repos"] == [] and h.launcher.settings_approved() is True  # the approval IS the new state
    hand_edit(h, repos=wide)  # back up to the older, wider approval: within it before A1
    assert h.launcher.settings_approved() is False
    status, body = h.prepare()
    assert status == 409 and body["error"] == "settings unapproved" and not h.jobs.spawned
    h2 = restart(h)  # the B8a H1 check at load (a hand edit while the collector was down)
    snap = h2.launcher.snapshot()
    assert snap["settings_approved"] is False and snap["settings_alert"] is True
    assert h2.launcher.counts["settings_unapproved"] >= 1


@pytest.mark.parametrize("field, tighter", [("max_runs", 2), ("wall_s", 600), ("cost_per_hour", 10.0)])
def test_an_approved_tightening_re_signs_so_loosening_it_back_by_hand_is_refused(tmp_path, field, tighter):
    h = H(tmp_path)
    looser = h.launcher.settings().limits()[field]
    assert tighter < looser
    assert h.change(limits(h, **{field: tighter}))[0] == 200
    assert approved_doc(h)[field] == tighter and h.launcher.settings_approved() is True
    hand_edit(h, **{field: looser})
    assert h.launcher.settings_approved() is False
    assert h.prepare()[1]["error"] == "settings unapproved" and not h.jobs.spawned
    assert restart(h).launcher.snapshot()["settings_alert"] is True


@pytest.mark.parametrize("make", [remove, lambda h: limits(h, max_runs=2)], ids=["removal", "tightening"])
def test_a_cancelled_failed_or_expired_hello_leaves_the_settings_and_the_approval_unchanged(tmp_path, make):
    h = H(tmp_path)
    before = h.settings_path.read_bytes()
    assert h.launcher.change_settings(make(h))[1]["error"] == "hello required"  # the direct save is refused
    hello_change(h, make(h))  # prepared, then cancelled: the app never commits
    _, body = hello_change(h, make(h))
    assert h.launcher.commit_settings({**body, "signature": MALLORY.sign_b64(launcher.SETTINGS_PURPOSE, b"x")})[0] == 403
    assert h.launcher.commit_settings(body)[1]["error"] == "unknown change"  # the refused try spent it (review R3)
    _, body = hello_change(h, make(h))
    h.clock.advance(launcher.PREPARE_TTL_S + 1)
    assert h.launcher.commit_settings(body)[1]["error"] == "expired"
    assert h.settings_path.read_bytes() == before  # nothing saved: the repos, the limits and the approval as they were
    assert h.launcher.settings_approved() is True and h.prepare()[0] == 200


def test_the_hello_summary_names_the_removed_repo_and_the_tightened_limit(tmp_path):
    h = H(tmp_path)
    full = h.launcher.prepare_settings({"change": remove(h), "privacy": "full"})[1]["summary"].split("\n")
    assert "Change: remove a launch repo" in full
    assert f"Repo removed: Work repo (id {h.repo_id})" in full  # no path above privacy off
    assert "After the change: template ref HEAD; 0 launch repos" in full
    off = h.launcher.prepare_settings({"change": remove(h), "privacy": "off"})[1]["summary"].split("\n")
    assert f"Repo removed: Work repo (id {h.repo_id}) at {launcher._ascii_line(str(h.work), 260)}" in off
    tight = h.launcher.prepare_settings({"change": limits(h, max_runs=2)})[1]["summary"]
    assert "Change: change the limits" in tight and "runs at once 3 -> 2" in tight and "Repo removed" not in tight


def test_a_limit_raised_by_hand_is_named_in_the_summary_of_a_removal_or_tightening(tmp_path):
    """Review R1: a removal or a tightening re-signs every limit, so one raised by hand above the last approval is
    shown ("Limits last approved: ...") before Hello is asked, like a hand-added repo."""
    h = H(tmp_path)
    for change in (remove(h), limits(h, max_runs=5)):  # approved state: an app loosening shows old -> new only
        assert "Limits last approved" not in h.launcher.prepare_settings({"change": change})[1]["summary"]
    hand_edit(h, max_runs=6)
    assert h.launcher.settings_approved() is False
    for change in (remove(h), limits(h, wall_s=600)):
        lines = h.launcher.prepare_settings({"change": change})[1]["summary"].split("\n")
        assert "Limits last approved: runs at once 3; minutes per run 120; cost alert $30.00/h" in lines, change
    approved = launcher.load_settings(h.settings_path).approved
    approved.doc["max_runs"] = "x"  # a malformed approved value is shown as text, never raises
    s = launcher.settings_summary(h.launcher.settings(), h.launcher.settings(), remove(h), "full", "f" * 64, approved.doc)
    assert "Limits last approved: runs at once x;" in s


def test_requests_off_stays_instant_and_the_next_hello_change_locks_it_off(tmp_path):
    h = H(tmp_path)
    assert h.change({"requests": True})[0] == 200
    assert h.launcher.change_settings({"requests": False})[0] == 200  # no Hello: the emergency off switch
    assert approved_doc(h).get("requests") is True  # "off, but not locked" until the next Hello change
    hand_edit(h, requests=True)
    assert h.launcher.settings_approved() is True  # (the known, documented gap the UI names)
    hand_edit(h, requests=False)
    assert h.change(limits(h, max_runs=2))[0] == 200  # A1: a tightening re-signs, without requests
    assert "requests" not in approved_doc(h)
    hand_edit(h, requests=True)
    assert h.launcher.settings_approved() is False
