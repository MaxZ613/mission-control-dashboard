"""Stage 4 B8c: launch requests (docs/briefs/s4-b8c-requests.md, Draft 2). An agent ASKS for a launch on the ingest
channel; the request is validated against the dialog's options, pinned (launch repo HEAD, template version), and only a
normal Hello prepare/commit built from the STORED fields launches it. The real launcher over temp git repos, B7's fakes,
B1's real Presence with its fixed test keys, temp LOCALAPPDATA only."""
import dataclasses
import json
import os
import re
import threading
import uuid
from pathlib import Path

import pytest

from core.agents import api, channel, hook_ingest, launcher, schema
from core.agents import projections as pj
from core.agents.store import Store
from tests import agents_a5_fixtures as a5
from tests.test_agents_b7 import ALICE, H, NOW, SALT, _temp_home, by_type, commit_files, git, result  # noqa: F401
from tests.test_agents_b8a import BRIEF, fix, implement, ph, review, step
from tests.test_agents_b7 import restart
from tests.test_agents_b7 import demo_client  # noqa: F401 (b9b review R5: the demo app fixture)

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

SESSION = "0a1b2c3d-0000-4000-8000-0000000000aa"
DROP = object()
ME = "0a1b2c3d-0000-4000-8000-00000000c1a0"  # one claimed session (a duplicate names the open id only to it)
OTHER = "0a1b2c3d-0000-4000-8000-00000000c1a1"


def on(h: H) -> None:
    status, body = h.change({"requests": True})
    assert status == 200, body
    assert h.launcher.snapshot()["requests_on"] is True


def ask(h: H, **over):
    body = {"template": "smoke", "repo": h.repo_id}
    body.update(over)
    return h.launcher.request_launch({k: v for k, v in body.items() if v is not DROP})


def asked(h: H, **over) -> str:
    status, body = ask(h, **over)
    assert status == 200, body
    assert set(body) == {"ok", "request_id", "state"} and body["state"] == "open"
    return body["request_id"]


def brief_ask(h: H, slot=4, **over) -> str:
    return asked(h, template="brief", brief=BRIEF, slot=slot, **over)


def prepare(h: H, request_id: str, privacy="full"):
    return h.launcher.prepare({"request_id": request_id, "privacy": privacy})


def ended(h: H) -> list[tuple[str, str]]:
    return [(e["data"]["request_id"], e["data"]["reason"]) for e in by_type(h.events, "launch.request_ended")]


def open_ids(h: H) -> list[str]:
    return [r["request_id"] for r in h.launcher.snapshot()["requests"]]


# --- the switch: off by default, Hello to turn on (H2) --------------------------------------------------------------------------
def test_requests_are_off_by_default_and_turning_them_on_needs_hello_but_off_does_not(tmp_path):
    h = H(tmp_path)
    assert ask(h) == (403, {"error": "requests off"}) and h.launcher.snapshot()["requests_on"] is False
    assert h.launcher.change_settings({"requests": True})[1]["error"] == "hello required"
    assert h.launcher.change_settings({"requests": False})[0] == 200  # off -> off: nothing to approve
    status, prepared = h.launcher.prepare_settings({"change": {"requests": True}})
    assert status == 200 and "Launch requests: off -> on" in prepared["summary"]
    assert "Change: allow launch requests" in prepared["summary"]
    on(h)
    assert launcher.load_settings(h.settings_path).approved.doc["requests"] is True
    asked(h)
    assert h.launcher.change_settings({"requests": False})[0] == 200  # turning off never needs Hello
    assert h.launcher.settings_approved() is True and h.launcher.snapshot()["requests_on"] is False
    assert h.launcher.change_settings({"requests": True})[1]["error"] == "hello required"  # on again: Hello again


def test_a_b8a_era_approval_file_still_loads_and_stays_approved_and_means_off(tmp_path):
    h = H(tmp_path)
    doc = json.loads(h.settings_path.read_text())
    assert "requests" not in doc and "requests" not in doc["approved"]["doc"]  # the B8a shape, byte for byte
    assert h.launcher.settings_approved() is True and launcher.load_settings(h.settings_path).requests is False
    assert "requests" not in launcher.approval_doc(launcher.LaunchSettings())
    assert launcher.approval_doc(launcher.LaunchSettings(requests=True))["requests"] is True


def test_requests_count_as_on_only_when_the_file_and_the_approved_doc_both_say_so(tmp_path):
    h = H(tmp_path)
    settings = h.launcher.settings()
    assert h.launcher._requests_on(dataclasses.replace(settings, requests=True), approved=True) is False
    doc = json.loads(h.settings_path.read_text())
    doc["requests"] = True  # a hand edit: the approval doesn't say so
    h.settings_path.write_text(json.dumps(doc))
    assert h.launcher.settings_approved() is False
    assert ask(h) == (409, {"error": "settings unapproved"})
    assert h.launcher.snapshot()["requests_on"] is False


def test_a_hand_edit_after_turning_requests_on_refuses_requests_as_unapproved(tmp_path):
    h = H(tmp_path)
    on(h)
    doc = json.loads(h.settings_path.read_text())
    doc["repos"].append({"id": "h:00000000000000ff", "path": str(tmp_path / "work"), "name": "Sneaky"})
    h.settings_path.write_text(json.dumps(doc))
    assert ask(h) == (409, {"error": "settings unapproved"})


# --- ingest validation (fixed errors only, nothing echoed) ----------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    None, [], "x", {}, {"template": "smoke"}, {"repo": "r"}, {"template": "smoke", "repo": "R", "prompt": "x"},
    {"template": 5, "repo": "R"}, {"template": "", "repo": "R"}, {"template": "s" * 301, "repo": "R"},
    {"template": "smoke", "repo": "R", "slot": "4"}, {"template": "smoke", "repo": "R", "slot": True},
    {"template": "smoke", "repo": "R", "slot": 4.0}, {"template": "smoke", "repo": "R", "claimed_session": "abc"},
    {"template": "smoke", "repo": "R", "model": ["haiku"]}, {"template": "smoke", "repo": "R", "brief": {}},
])
def test_a_badly_shaped_request_is_refused_with_one_fixed_error(tmp_path, body):
    h = H(tmp_path)
    on(h)
    if isinstance(body, dict) and body.get("repo") == "R":
        body = {**body, "repo": h.repo_id}
    assert h.launcher.request_launch(body) == (400, {"error": "bad request"})
    assert h.launcher.snapshot()["requests"] == [] and not by_type(h.events, "launch.requested")


@pytest.mark.parametrize("over", [
    {"template": "nope"}, {"template": "../smoke"}, {"repo": "h:00000000000000ff"}, {"repo": "work"},
    {"model": "opus"}, {"brief": BRIEF}, {"slot": 4}, {"parent_launch": str(uuid.uuid4())},
    {"template": "brief"}, {"template": "brief", "brief": BRIEF}, {"template": "brief", "slot": 4},
    {"template": "brief", "brief": "docs/briefs/missing.md", "slot": 4},
    {"template": "brief", "brief": "docs/../README.md", "slot": 4}, {"template": "brief", "brief": "/etc/x.md", "slot": 4},
    {"template": "brief", "brief": BRIEF, "slot": 0}, {"template": "brief", "brief": BRIEF, "slot": 10},
])
def test_a_request_the_dialog_could_not_have_picked_is_not_an_option(tmp_path, over):
    h = H(tmp_path)
    on(h)
    secret = "canary-" + uuid.uuid4().hex
    status, body = ask(h, **over)
    assert (status, body) == (400, {"error": "not an option"})
    assert secret not in json.dumps(h.events) and h.launcher.snapshot()["requests"] == []
    assert h.launcher.counts["requests_refused"] == 1


def test_nothing_from_a_refused_body_is_echoed_or_logged(tmp_path, caplog):
    h = H(tmp_path)
    on(h)
    canary = "canary" + uuid.uuid4().hex[:12]
    for body in ({"template": canary, "repo": h.repo_id}, {"template": "smoke", "repo": canary},
                 {"template": "smoke", "repo": h.repo_id, "model": canary}, {canary: 1, "template": "smoke", "repo": "x"}):
        status, answer = h.launcher.request_launch(body)
        assert status == 400 and canary not in json.dumps(answer)
    assert canary not in caplog.text and canary not in json.dumps(h.events)


def test_the_repo_is_a_listed_id_or_its_absolute_path(tmp_path, monkeypatch):
    h = H(tmp_path)
    on(h)
    monkeypatch.chdir(tmp_path)
    assert ask(h, repo="work")[1] == {"error": "not an option"}  # relative: never resolved against the collector's cwd
    first = asked(h, repo=str(h.work), claimed_session=ME)
    assert h.launcher.snapshot()["requests"][0]["repo"] == h.repo_id
    assert asked(h, claimed_session=ME) == first  # the path and the id name the same repo: the identical no-op
    assert ask(h, repo=str(h.work / "docs"))[1] == {"error": "not an option"}  # inside it: not the listed path


def test_the_model_defaults_to_the_template_s_first_and_is_part_of_what_makes_a_request_identical(tmp_path):
    h = H(tmp_path)
    on(h)
    first = asked(h, claimed_session=ME)
    assert h.launcher.snapshot()["requests"][0]["model"] == "haiku"
    assert asked(h, model="haiku", claimed_session=ME) == first
    assert asked(h, model="claude-sonnet-5-5", claimed_session=ME) != first


# --- planner addition (C1a): a request id is a capability; a duplicate names it only to the session that opened it ------
def test_a_duplicate_names_the_open_request_only_to_the_session_that_opened_it(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h, claimed_session=ME)
    assert asked(h, claimed_session=ME) == rid
    for other in ({"claimed_session": OTHER}, {}):
        status, answer = ask(h, **other)
        assert (status, answer) == (200, {"ok": True, "state": "open"}) and rid not in json.dumps(answer)
    assert open_ids(h) == [rid] and len(by_type(h.events, "launch.requested")) == 1
    h2 = H(tmp_path / "b")
    on(h2)
    first = ask(h2)[1]["request_id"]  # opened without a session: no later asker gets its id, not even another sessionless one
    assert ask(h2) == (200, {"ok": True, "state": "open"}) and first not in json.dumps(ask(h2, claimed_session=ME))


# --- the bounds (H11): 3 open, the identical no-op ------------------------------------------------------------------------------
def test_at_most_three_open_requests_and_an_identical_one_is_a_no_op(tmp_path):
    h = H(tmp_path)
    on(h)
    ids = [brief_ask(h, slot=s, claimed_session=ME) for s in (1, 2, 3)]
    assert len(set(ids)) == 3 and open_ids(h) == ids
    assert ask(h, template="brief", brief=BRIEF, slot=4) == (429, {"error": "too many requests"})
    assert brief_ask(h, slot=2, claimed_session=ME) == ids[1]  # identical to an open one while full: still the no-op
    assert ask(h, template="brief", brief=BRIEF, slot=2) == (200, {"ok": True, "state": "open"})  # no id to others
    assert len(by_type(h.events, "launch.requested")) == 3
    dismissed = h.launcher.dismiss_requests({"request_id": ids[0]})
    assert dismissed == (200, {"ok": True, "dismissed": 1})
    assert brief_ask(h, slot=4) not in ids  # a dismissal frees a place at once (no cooldown: Draft 2 H11)
    assert h.launcher.dismiss_requests({"request_id": ids[2]})[0] == 200
    assert brief_ask(h, slot=1) not in ids  # nor does a dismissed request block asking for it again later


def test_a_full_book_refuses_before_any_git_runs(tmp_path):
    h = H(tmp_path)
    on(h)
    for s in (1, 2, 3):
        brief_ask(h, slot=s)
    calls = []
    real = h.launcher.git
    h.launcher.git = lambda *a, **kw: (calls.append(a), real(*a, **kw))[1]
    for _ in range(20):
        assert ask(h, template="brief", brief=BRIEF, slot=5)[0] == 429
    assert calls == []


def test_a_request_expires_after_24_hours(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    h.clock.advance(launcher.REQUEST_TTL_S - 1)
    h.launcher.tick()
    assert open_ids(h) == [rid] and 0 < h.launcher.snapshot()["requests"][0]["expires_in_s"] <= 1
    h.clock.advance(1)
    assert h.launcher.snapshot()["requests"] == []  # a read treats it as expired at once
    h.launcher.tick()
    assert ended(h) == [(rid, "expired")]
    assert prepare(h, rid)[1]["error"] == "request closed"
    assert json.loads(h.launcher._state_path().read_text())["requests"] == []


def test_open_requests_survive_a_restart(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = brief_ask(h, claimed_session=SESSION)
    again = H(tmp_path)  # a new launcher over the same store and settings
    view = again.launcher.snapshot()["requests"]
    assert [r["request_id"] for r in view] == [rid] and view[0]["claimed_session"] == SESSION
    assert view[0]["brief"] == BRIEF and view[0]["slot"] == 4
    status, prepared = prepare(again, rid)
    assert status == 200 and again.commit(prepared)[0] == 200


def test_a_state_file_holding_a_tampered_request_drops_it(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    path = h.launcher._state_path()
    doc = json.loads(path.read_text())
    doc["requests"][0]["model"] = "--dangerously-skip-permissions"
    doc["requests"].append({**doc["requests"][0], "request_id": "x"})
    path.write_text(json.dumps(doc))
    assert H(tmp_path).launcher.snapshot()["requests"] == [] and rid


@pytest.mark.parametrize("tamper", ["ts_lines", "ts_other", "future"])
def test_a_state_file_request_with_a_forged_time_is_dropped(tmp_path, tamper):
    # review R1: created_ts goes into the signed summary ("made <ts>"), and a future wall would never expire
    h = H(tmp_path)
    on(h)
    asked(h)
    path = h.launcher._state_path()
    doc = json.loads(path.read_text())
    item = doc["requests"][0]
    if tamper == "ts_lines":
        item["created_ts"] = "x\nTemplate: Harmless (smoke)\nCallout"
    elif tamper == "ts_other":
        item["created_ts"] = launcher.now_ts(item["created_wall"] - 1)
    else:
        item["created_wall"] = h.launcher.wall() + 3600
        item["created_ts"] = launcher.now_ts(item["created_wall"])
    path.write_text(json.dumps(doc))
    assert H(tmp_path).launcher.snapshot()["requests"] == []


def test_a_state_file_past_the_cap_ends_the_extra_request_as_history(tmp_path):
    # second review nit: never dropped silently
    h = H(tmp_path)
    on(h)
    asked(h)
    path = h.launcher._state_path()
    doc = json.loads(path.read_text())
    extra = [{**doc["requests"][0], "request_id": str(uuid.uuid4())} for _ in range(3)]
    doc["requests"] += extra
    path.write_text(json.dumps(doc))
    again = H(tmp_path)
    assert len(again.launcher.snapshot()["requests"]) == 3
    assert ended(again) == [(extra[-1]["request_id"], "over_cap")]


# --- approving: prepare from the stored fields, commit consumes (H6) -----------------------------------------------------------
def test_an_approved_request_launches_its_stored_fields_once_and_ends_approved(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = brief_ask(h, claimed_session=SESSION)
    status, prepared = prepare(h, rid)
    assert status == 200, prepared
    lines = prepared["summary"].split("\n")
    assert lines[0].startswith("Requested by an agent: made ") and "may have been written by an agent" in lines[0]
    assert lines[1] == f"Request: {rid}" and lines[2] == f"Claimed session: {SESSION}"
    assert re.fullmatch(r"Brief blob: [0-9a-f]{12}; last changed in [0-9a-f]{12} at \S+", lines[3])
    assert "Brief (first lines):" not in lines  # privacy full: no brief text
    assert open_ids(h) == [rid]  # a prepare never consumes
    status, body = h.commit(prepared)
    assert status == 200, body
    record = h.record(prepared["launch_id"])
    assert record.params == {"brief_path": BRIEF, "slot": 4} and record.template_id == "brief" and record.model == "haiku"
    assert open_ids(h) == [] and ended(h) == [(rid, "approved")]
    end = by_type(h.events, "launch.request_ended")[0]
    assert end["data"]["launch_id"] == prepared["launch_id"]
    assert prepare(h, rid)[1]["error"] == "request closed" and len(h.jobs.spawned) == 1


def test_the_request_section_is_inside_the_signed_summary(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    _, prepared = prepare(h, rid)
    without = "\n".join(line for line in prepared["summary"].split("\n")
                        if not line.startswith(("Requested by an agent", "Request:", "Claimed session")))
    assert without != prepared["summary"]
    status, _ = h.commit(prepared, signature=h.proof(prepared, summary=without))
    assert status == 403 and not h.jobs.spawned and open_ids(h) == [rid]
    assert "Claimed session: none given" in prepared["summary"]


def test_at_privacy_off_the_summary_shows_the_brief_s_first_lines(tmp_path):
    h = H(tmp_path, launch_files={"README.md": "x", BRIEF: "\n# Do the thing\n\nline two\n3\n4\n5\n6 hidden\n"})
    on(h)
    rid = brief_ask(h)
    _, prepared = prepare(h, rid, privacy="off")
    lines = prepared["summary"].split("\n")
    at = lines.index("Brief (first lines):")
    assert lines[at + 1:at + 6] == ["  | # Do the thing", "  | line two", "  | 3", "  | 4", "  | 5"]
    assert "6 hidden" not in prepared["summary"]


@pytest.mark.parametrize("body", [{"request_id": "R", "template_id": "smoke"}, {"request_id": "R", "repo": "x"},
                                  {"request_id": 5}, {"request_id": "not-a-uuid"}, {"request_id": "R", "privacy": "x"},
                                  {"request_id": "R", "params": {"brief_path": "x"}}])
def test_a_request_s_prepare_takes_only_its_id_and_privacy(tmp_path, body):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    body = {k: (rid if v == "R" else v) for k, v in body.items()}
    status, answer = h.launcher.prepare(body)
    assert status == 400 and answer["error"] == "invalid request" and open_ids(h) == [rid]


def test_an_unknown_request_prepares_nothing(tmp_path):
    h = H(tmp_path)
    on(h)
    status, body = prepare(h, str(uuid.uuid4()))
    assert (status, body["error"]) == (409, "request closed") and not h.launcher._pending


def test_prepare_refuses_when_requests_went_off(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    doc = json.loads(h.settings_path.read_text())
    doc.pop("requests")  # by hand, between two ticks: the request is still in the book
    h.settings_path.write_text(json.dumps(doc))
    assert prepare(h, rid)[1]["error"] == "requests off"


def test_commit_refuses_when_the_request_was_dismissed_after_prepare(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    _, prepared = prepare(h, rid)
    assert h.launcher.dismiss_requests({"request_id": rid})[0] == 200
    status, body = h.commit(prepared)
    assert (status, body["error"]) == (409, "request closed") and not h.jobs.spawned
    assert ended(h) == [(rid, "dismissed")]


def test_commit_refuses_when_requests_went_off_after_prepare_even_before_a_tick(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    _, prepared = prepare(h, rid)
    doc = json.loads(h.settings_path.read_text())
    doc.pop("requests")  # a tightening: the settings stay approved, the request is still in the book
    h.settings_path.write_text(json.dumps(doc))
    assert h.launcher.settings_approved() is True and open_ids(h) == [rid]
    status, body = h.commit(prepared)
    assert (status, body["error"]) == (409, "request closed") and not h.jobs.spawned


def test_commit_refuses_an_expired_request_even_with_a_fresh_prepare(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    h.clock.advance(launcher.REQUEST_TTL_S - 30)
    _, prepared = prepare(h, rid)
    h.clock.advance(60)  # past 24 h, still inside the prepare's 5 minutes
    status, body = h.commit(prepared)
    assert (status, body["error"]) == (409, "request closed") and not h.jobs.spawned


def test_two_approvals_of_one_request_racing_launch_it_exactly_once(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    preps = [prepare(h, rid)[1] for _ in range(2)]
    gate, answers = threading.Barrier(2), []

    def go(prepared):
        gate.wait()
        answers.append(h.commit(prepared))

    threads = [threading.Thread(target=go, args=(p,)) for p in preps]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(s for s, _ in answers) == [200, 409] and len(h.jobs.spawned) == 1
    assert next(b for s, b in answers if s == 409)["error"] == "request closed"
    assert ended(h) == [(rid, "approved")]


def test_a_failed_state_save_at_commit_puts_the_request_back(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    _, prepared = prepare(h, rid)
    real = h.launcher._save_state

    def broken():
        raise OSError("disk full")

    h.launcher._save_state = broken
    status, _ = h.commit(prepared)
    h.launcher._save_state = real
    assert status != 200 and not h.jobs.spawned and open_ids(h) == [rid] and ended(h) == []
    _, prepared = prepare(h, rid)
    assert h.commit(prepared)[0] == 200


def test_a_failed_state_save_at_ingest_keeps_no_request(tmp_path):
    h = H(tmp_path)
    on(h)

    def broken():
        raise OSError("disk full")

    h.launcher._save_state = broken
    assert ask(h) == (503, {"error": "busy"})
    assert h.launcher._requests == {} and not by_type(h.events, "launch.requested")


# --- re-validation at approval: permanent ends it, transient leaves it (H1, H4) ------------------------------------------------
def test_a_brief_edited_after_the_request_is_a_version_mismatch_that_ends_it(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = brief_ask(h)
    commit_files(h.work, {BRIEF: "an agent rewrote the brief"})
    status, body = prepare(h, rid)
    assert (status, body["error"]) == (409, "version mismatch")
    assert open_ids(h) == [] and ended(h) == [(rid, "refused_at_approval")]


def test_a_template_changed_after_the_request_is_a_version_mismatch(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    doc = json.loads((h.dash / "pipeline-templates" / "smoke.json").read_text())
    doc["max_turns"] = 2
    commit_files(h.dash, {"pipeline-templates/smoke.json": json.dumps(doc)})
    assert prepare(h, rid)[1]["error"] == "version mismatch" and ended(h) == [(rid, "refused_at_approval")]


def test_a_transient_refusal_leaves_the_request_open(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    real = h.launcher.cli
    h.launcher.cli = lambda: None
    assert prepare(h, rid)[0:2][0] == 503 and open_ids(h) == [rid] and ended(h) == []
    h.launcher.cli = real
    assert prepare(h, rid)[0] == 200


def test_a_removed_repo_ends_the_request(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    assert h.change({"repo_remove": {"id": h.repo_id}})[0] == 200  # (A1: through Hello)
    assert prepare(h, rid)[1]["error"] == "unknown repo" and ended(h) == [(rid, "refused_at_approval")]


def test_the_permanent_refusals_are_launch_error_codes():
    assert {"version mismatch", "unknown repo", "out of order", "fix round cap", "unknown parent"} \
        <= launcher.PERMANENT_REFUSALS
    for transient in ("limit reached", "too many pending", "no cli", "presence unavailable", "parent running",
                      "step running", "settings unapproved", "request closed", "requests off"):
        assert transient not in launcher.PERMANENT_REFUSALS


@pytest.mark.parametrize("error", ["settings in base", "review files in commit", "instructions changed",
                                   "worktree exists"])
def test_refusals_that_never_clear_by_waiting_end_the_request(tmp_path, monkeypatch, error):
    # second review L3: these held a slot for 24 h before
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    source = Path(launcher.__file__).read_text(encoding="utf-8")
    assert f'"{error}"' in source.split("PERMANENT_REFUSALS =")[0]  # a code the launcher really raises

    def refusing(self, body, request=None):
        raise launcher.LaunchError(409, error, "x")
    monkeypatch.setattr(launcher.Launcher, "_prepare", refusing)
    assert prepare(h, rid)[1]["error"] == error
    assert open_ids(h) == [] and ended(h) == [(rid, "refused_at_approval")]


def _index_entry(repo: Path, mode: str, path: str, like: str) -> None:
    """Commit `path` with git mode `mode` and `like`'s content, written to the index only (no symlink privilege needed,
    and two paths that differ only in case can sit side by side even on a case-insensitive disk)."""
    sha = git(repo, "rev-parse", f"HEAD:{like}")
    git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    git(repo, "commit", "-q", "-m", f"index {path}")


@pytest.mark.parametrize("case", ["symlink", "executable", "twin"])
def test_a_brief_that_is_not_a_plain_file_or_has_a_case_twin_is_not_an_option(tmp_path, case):
    # second review L2: mode 100644 only, and no other path that differs from it only in case
    h = H(tmp_path)
    on(h)
    name = {"symlink": "docs/briefs/link.md", "executable": "docs/briefs/run.md", "twin": BRIEF}[case]
    if case == "twin":
        _index_entry(h.work, "100644", BRIEF.replace("b1", "B1"), BRIEF)
    else:
        _index_entry(h.work, "120000" if case == "symlink" else "100755", name, BRIEF)
    assert ask(h, template="brief", brief=name, slot=4) == (400, {"error": "not an option"})
    assert open_ids(h) == []


@pytest.mark.parametrize("case", ["symlink", "executable", "twin"])
def test_a_direct_launch_and_the_dialog_s_list_refuse_the_same_briefs_as_a_request(tmp_path, case):
    """b9b A2 (stage-end security review): a direct prepare checked only `cat-file -t == blob` (true for a symlink, an
    executable and a case twin too), and the dialog listed them. Both now hold the request's rule (brief_blob_ok)."""
    h = H(tmp_path)
    name = {"symlink": "docs/briefs/link.md", "executable": "docs/briefs/run.md", "twin": BRIEF}[case]
    if case == "twin":
        _index_entry(h.work, "100644", BRIEF.replace("b1", "B1"), BRIEF)
    else:
        _index_entry(h.work, "120000" if case == "symlink" else "100755", name, BRIEF)
    status, body = h.prepare(template_id="brief", params={"brief_path": name, "slot": 4})
    assert (status, body["error"]) == (400, "invalid brief")
    briefs = h.launcher.options({"repo": h.repo_id, "privacy": "off"})[1]["briefs"]
    assert name not in briefs and (case == "twin" or BRIEF in briefs)  # the plain brief beside it is still listed


def test_the_dialog_s_brief_listing_reads_the_mode_and_path_only(tmp_path):
    """b9b review R5: A2 dropped --name-only for the mode, so each entry cost ~53 more bytes of the read cap (128 KB:
    ~1,400 entries, screenshots included, and the newest briefs sort last). The listing asks git for the mode and the
    path only; a brief in a sub-folder is still listed and a picture never is."""
    h = H(tmp_path)
    nested, shot = "docs/briefs/stage-9/deep-step.md", "docs/briefs/stage-9-shots/agents-page.png"
    _index_entry(h.work, "100644", nested, BRIEF)
    _index_entry(h.work, "100644", shot, BRIEF)
    seen = []
    real = h.launcher.git

    def spy(cwd, args, *rest, **kw):
        seen.append(list(args))
        return real(cwd, args, *rest, **kw)

    h.launcher.git = spy
    briefs = h.launcher.options({"repo": h.repo_id, "privacy": "off"})[1]["briefs"]
    assert nested in briefs and BRIEF in briefs and shot not in briefs
    listing = [a for a in seen if a[:1] == ["ls-tree"] and a[-1] == "docs/briefs/"]
    assert listing and all(launcher.BRIEF_LISTING_FORMAT in a for a in listing)
    out = real(h.work, listing[0]).out.decode()
    assert f"100644\t{nested}\0" in out and " blob " not in out  # the mode and the path, nothing else


def test_the_demo_dialog_still_lists_its_briefs(demo_client):
    """b9b review R5: the demo's fake git printed bare names for the brief listing, so after A2 (which reads the mode)
    the demo's dialog listed no brief and e2e/agents-pipeline.spec.ts could not pick one."""
    from tests.test_agents_b7 import signed
    from tools import demo_agents
    client, _app = demo_client
    answer = signed(client, "POST", "/api/agents/launch/options", {"repo": "h:7a6b5c4d3e2f1a0b", "privacy": "off"})
    assert answer.status_code == 200, answer.json()
    assert answer.json()["briefs"] == list(demo_agents.DEMO_BRIEFS)


def test_a_prepare_checks_the_brief_blob_again(tmp_path, monkeypatch):
    # second review L2: also at prepare (a request that got past the ingest check, from a reloaded state say)
    h = H(tmp_path)
    on(h)
    monkeypatch.setattr(launcher, "brief_blob_ok", lambda *a: True)
    rid = brief_ask(h)
    monkeypatch.undo()
    assert launcher.brief_blob_ok(h.launcher.git, h.work, git(h.work, "rev-parse", "HEAD"), BRIEF) is True
    monkeypatch.setattr(launcher, "brief_blob_ok", lambda *a: False)
    assert prepare(h, rid)[1]["error"] == "invalid brief"
    assert open_ids(h) == [] and ended(h) == [(rid, "refused_at_approval")]


# --- dismiss and requests off (H13) ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("body", [None, [], {}, {"all": False}, {"all": 1}, {"request_id": "x"},
                                  {"request_id": "R", "all": True}, {"request_ids": ["R"]}])
def test_a_badly_shaped_dismissal_is_refused(tmp_path, body):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    if isinstance(body, dict):
        body = {k: (rid if v == "R" else [rid] if v == ["R"] else v) for k, v in body.items()}
    assert h.launcher.dismiss_requests(body)[0] == 400 and open_ids(h) == [rid]


def test_dismiss_one_or_all(tmp_path):
    h = H(tmp_path)
    on(h)
    ids = [brief_ask(h, slot=s) for s in (1, 2, 3)]
    assert h.launcher.dismiss_requests({"request_id": str(uuid.uuid4())})[1]["error"] == "unknown request"
    assert h.launcher.dismiss_requests({"request_id": ids[1]}) == (200, {"ok": True, "dismissed": 1})
    assert h.launcher.dismiss_requests({"all": True}) == (200, {"ok": True, "dismissed": 2})
    assert sorted(ended(h)) == sorted((i, "dismissed") for i in ids)
    assert h.launcher.dismiss_requests({"all": True}) == (200, {"ok": True, "dismissed": 0})
    assert json.loads(h.launcher._state_path().read_text())["requests"] == []


def test_turning_requests_off_ends_the_open_ones(tmp_path):
    h = H(tmp_path)
    on(h)
    ids = [brief_ask(h, slot=s) for s in (1, 2)]
    assert h.launcher.change_settings({"requests": False})[0] == 200
    assert open_ids(h) == [] and sorted(ended(h)) == sorted((i, "requests_off") for i in ids)


def test_turning_requests_off_ends_them_before_the_save_even_when_the_save_fails(tmp_path, monkeypatch):
    # review R3: no commit can slip in between the saved "off" and the ending; a failed save still fails closed
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    seen = []

    def failing_save(*a, **k):
        seen.append(open_ids(h))
        raise OSError("disk full")
    monkeypatch.setattr(launcher, "save_settings", failing_save)
    assert h.launcher.change_settings({"requests": False})[0] == 500
    assert seen == [[]] and ended(h) == [(rid, "requests_off")]


def test_an_ingest_validated_while_requests_went_off_is_refused_and_the_off_saves_under_the_lock(tmp_path, monkeypatch):
    # second review L1: the insert re-reads the settings under the lock; the end and the save hold it together
    h = H(tmp_path)
    on(h)
    validated = launcher.Launcher._validated_ask

    def then_off(self, *a, **k):
        result = validated(self, *a, **k)
        assert h.launcher.change_settings({"requests": False})[0] == 200
        return result
    monkeypatch.setattr(launcher.Launcher, "_validated_ask", then_off)
    assert ask(h) == (403, {"error": "requests off"}) and open_ids(h) == []
    monkeypatch.setattr(launcher.Launcher, "_validated_ask", validated)
    on(h)
    asked(h)
    held = []
    save = launcher.save_settings

    def watching_save(*a, **k):
        other = threading.Thread(target=lambda: held.append(not h.launcher._lock.acquire(timeout=0.05)))
        other.start()
        other.join()
        return save(*a, **k)
    monkeypatch.setattr(launcher, "save_settings", watching_save)
    assert h.launcher.change_settings({"requests": False})[0] == 200
    assert held == [True] and open_ids(h) == []


def test_a_tick_ends_requests_when_the_file_says_on_but_the_approval_does_not(tmp_path):
    # second review L4: a B8a-era approval with the file hand-edited to on: never on, and the open ones end
    h = H(tmp_path)
    before = json.loads(h.settings_path.read_text())  # approved, without requests
    on(h)
    rid = asked(h)
    h.settings_path.write_text(json.dumps({**before, "requests": True}))
    assert launcher.requests_allowed_by_file(h.launcher.settings()) is False
    h.launcher.tick()
    assert open_ids(h) == [] and ended(h) == [(rid, "requests_off")]


def test_a_hand_edited_on_is_shown_as_off_and_needs_hello_to_turn_on(tmp_path):
    # review R2: the summary's "before" is the APPROVED state, and turning on always needs Hello
    h = H(tmp_path)
    doc = json.loads(h.settings_path.read_text())
    doc["requests"] = True  # a hand edit: the approval never allowed requests
    h.settings_path.write_text(json.dumps(doc))
    assert h.launcher.change_settings({"requests": True})[1]["error"] == "hello required"
    status, prepared = h.launcher.prepare_settings({"change": {"requests": True}})
    assert status == 200 and "Launch requests: off -> on" in prepared["summary"]
    status, prepared = h.launcher.prepare_settings({"change": {"approve": "current"}})
    assert status == 200 and "Launch requests: off -> on" in prepared["summary"]


def test_a_hand_edit_turning_requests_off_ends_them_at_the_next_tick(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    doc = json.loads(h.settings_path.read_text())
    doc.pop("requests")
    h.settings_path.write_text(json.dumps(doc))
    h.launcher.tick()
    assert open_ids(h) == [] and ended(h) == [(rid, "requests_off")]


def test_a_hello_outage_never_ends_requests(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = asked(h)
    h.launcher.presence = None
    h.launcher.tick()
    assert ended(h) == [] and rid in h.launcher._requests


# --- pipelines: parent_launch (H3) -----------------------------------------------------------------------------------------------
def test_an_implementer_asks_for_its_own_review_while_running_and_it_is_approved_after_it_ends(tmp_path):
    h = ph(tmp_path)
    on(h)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement, finish=False)
    assert impl.status != "ended"
    rid = asked(h, template="second-reviewer", parent_launch=launcher.short_id(impl.launch_id),
                claimed_session=impl.session_id)
    view = h.launcher.snapshot()["requests"][0]
    assert view["parent_launch"] == impl.launch_id and view["model"] == "opus"  # the short id resolved to the full one
    status, body = prepare(h, rid)
    assert (status, body["error"]) == (409, "parent running") and open_ids(h) == [rid]  # transient: still open
    h.jobs.finish(h.jobs.spawned[-1]["pid"], result(impl.session_id))
    h.launcher.tick()
    status, prepared = prepare(h, rid)
    assert status == 200, prepared
    assert h.commit(prepared)[0] == 200
    rev = h.record(prepared["launch_id"])
    assert rev.parent_launch == impl.launch_id and rev.pipeline_id == impl.pipeline_id and rev.step == "second-reviewer"
    assert rev.params == impl.params and ended(h) == [(rid, "approved")]


def test_a_full_parent_id_works_and_a_fix_round_follows_a_reviewer(tmp_path):
    h = ph(tmp_path)
    on(h)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    _, rev = step(h, "second-reviewer", parent=impl.launch_id, write=review("changes"))
    asked(h, template="fix-round", parent_launch=rev.launch_id)
    assert ask(h, template="fix-round", parent_launch=impl.launch_id)[1] == {"error": "not an option"}  # wrong step


@pytest.mark.parametrize("over", [{}, {"parent_launch": "deadbeef"}, {"parent_launch": "DEADBEEF"},
                                  {"parent_launch": str(uuid.uuid4())}, {"brief": BRIEF}, {"slot": 4},
                                  {"parent_launch": "P", "brief": BRIEF}, {"parent_launch": "P", "slot": 4}])
def test_a_later_step_s_request_needs_a_known_parent_and_carries_no_params(tmp_path, over):
    h = ph(tmp_path)
    on(h)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    over = {k: (impl.launch_id if v == "P" else v) for k, v in over.items()}
    assert ask(h, template="second-reviewer", **over)[1] == {"error": "not an option"}


def test_an_ambiguous_short_parent_id_is_not_an_option(tmp_path, monkeypatch):
    h = ph(tmp_path)
    on(h)
    _, one = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    _, two = step(h, "implementer", params={"brief_path": BRIEF, "slot": 5}, write=implement)
    monkeypatch.setattr(launcher, "short_id", lambda launch_id: "deadbeef")
    assert ask(h, template="second-reviewer", parent_launch="deadbeef")[1] == {"error": "not an option"}
    asked(h, template="second-reviewer", parent_launch=one.launch_id)  # the full id is never ambiguous


def test_a_request_s_parent_goes_through_link_at_prepare(tmp_path):
    h = ph(tmp_path)
    on(h)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    rid = asked(h, template="second-reviewer", parent_launch=impl.launch_id)
    step(h, "second-reviewer", parent=impl.launch_id, write=review("changes"))  # the user reviewed it by hand meanwhile
    status, body = prepare(h, rid)
    assert (status, body["error"]) == (409, "step running") and open_ids(h) == [rid]


# --- the ingest route over the channel (H9) --------------------------------------------------------------------------------------
class SlowLauncher:
    def __init__(self):
        self.entered, self.release, self.bodies = threading.Event(), threading.Event(), []

    def request_launch(self, body):
        self.bodies.append(body)
        self.entered.set()
        self.release.wait(10)
        return 200, {"ok": True, "request_id": str(uuid.uuid4()), "state": "open"}


@pytest.fixture
def ch(tmp_path):
    made = a5.Harness(tmp_path)
    yield made
    made.close()


def post_request(port, obj, key=a5.INGEST_KEY):
    status, _h, answer, _a = a5.signed(port, key, "POST", hook_ingest.REQUEST_ROUTE, obj)
    return status, json.loads(answer) if answer else None


def test_the_request_route_shares_the_ingest_principal_and_answers_fixed_errors(ch):
    assert post_request(ch.port, {"template": "smoke", "repo": "x"}) == (503, {"error": "launcher unavailable"})
    assert post_request(ch.port, {"template": "smoke"}, key=a5.APP_KEY)[0] == 401  # the app key is not the agents'
    ch.collector.stop.set()
    assert post_request(ch.port, {"template": "smoke", "repo": "x"}) == (503, {"error": "shutting down"})
    ch.collector.stop.clear()

    class Broken:
        def request_launch(self, body):
            raise RuntimeError("canary-trace")

    ch.collector.launcher = Broken()
    status, body = post_request(ch.port, {"template": "smoke", "repo": "x"})
    assert (status, body) == (503, {"error": "busy"})
    route = ch.server.routes_by_path[hook_ingest.REQUEST_ROUTE]["POST"]
    assert route.principal is ch.server.routes_by_path[hook_ingest.ROUTE]["POST"].principal
    status, _h, _a = a5.send(ch.port, "POST", hook_ingest.REQUEST_ROUTE, b"x" * 3000,
                                 [("X-MC-Auth", channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.REQUEST_ROUTE,
                                                                     b"x" * 3000)),
                                  ("Content-Type", "application/json")])
    assert status == 413  # max_body 2048


def test_a_flood_of_requests_never_starves_the_hooks(ch):
    slow = ch.collector.launcher = SlowLauncher()
    first = threading.Thread(target=post_request, args=(ch.port, {"template": "smoke", "repo": "x"}))
    first.start()
    try:
        assert slow.entered.wait(5)
        assert post_request(ch.port, {"template": "smoke", "repo": "y"})[0] == 503  # its pool of one is held
        for _ in range(3):
            assert ch.hook(a5.payload("Stop"))[0] == 200  # the hooks' own pool is untouched
    finally:
        slow.release.set()
        first.join(10)
    assert len(slow.bodies) == 1


def test_the_rate_limit_answers_429_on_the_request_route(tmp_path):
    bucket = hook_ingest.TokenBucket(burst=1, rate=0.0)
    made = a5.Harness(tmp_path, bucket=bucket)
    try:
        made.collector.launcher = SlowLauncher()
        made.collector.launcher.release.set()
        assert post_request(made.port, {"template": "smoke", "repo": "x"})[0] == 200
        assert post_request(made.port, {"template": "smoke", "repo": "x"}) == (429, {"error": "rate limited"})
    finally:
        made.close()


def test_the_request_tool_signs_with_the_ingest_token_and_prints_only_the_id_or_a_fixed_error(ch, capsys, tmp_path):
    from tools import request_launch as tool

    class Recorder:
        answer = None

        def __init__(self):
            self.bodies = []

        def request_launch(self, body):
            self.bodies.append(body)
            return self.answer

    seen = ch.collector.launcher = Recorder()
    rid = str(uuid.uuid4())
    seen.answer = (200, {"ok": True, "request_id": rid, "state": "open"})
    common = ["--port", str(ch.port), "--mc-dir", str(ch.secret_dir)]
    code = tool.main(["--template", "implementer", "--repo", str(tmp_path), "--brief", BRIEF, "--slot", "4", *common],
                     env={"CLAUDE_CODE_SESSION_ID": SESSION.upper()})
    out = capsys.readouterr().out
    assert code == 0 and out.startswith(f"request {rid} open") and a5.INGEST_KEY.hex() not in out
    assert seen.bodies[-1] == {"template": "implementer", "repo": os.path.abspath(str(tmp_path)), "brief": BRIEF, "slot": 4,
                               "claimed_session": SESSION}
    tool.main(["--template", "second-reviewer", "--repo", str(tmp_path), "--after", "1a2b3c4d", "--session", "nope",
               *common], env={})
    assert seen.bodies[-1] == {"template": "second-reviewer", "repo": os.path.abspath(str(tmp_path)),
                               "parent_launch": "1a2b3c4d"}  # a session that isn't a uuid is not sent
    capsys.readouterr()
    seen.answer = (400, {"error": "not an option"})
    assert tool.main(["--template", "x", "--repo", str(tmp_path), *common], env={}) == 1
    assert capsys.readouterr().out.strip() == "refused: not an option (HTTP 400)"
    seen.answer = (400, {"error": "Canary\nInjected"})
    tool.main(["--template", "x", "--repo", str(tmp_path), *common], env={})
    assert capsys.readouterr().out.strip() == "refused: refused (HTTP 400)"
    assert tool.main(["--template", "x", "--repo", str(tmp_path), "--port", str(ch.port), "--mc-dir",
                      str(tmp_path / "none")], env={}) == 2
    assert "no ingest token" in capsys.readouterr().out


# --- the store and the board (H7): history only ---------------------------------------------------------------------------------
def test_request_events_validate_and_the_board_ignores_them(tmp_path):
    h = H(tmp_path)
    on(h)
    rid = brief_ask(h, claimed_session=SESSION)
    h.launcher.dismiss_requests({"request_id": asked(h)})
    events = [e for e in h.events if e["type"] in schema.REQUEST_TYPES]
    assert len(events) == 3
    for event in events:
        schema.validate_event(event)
        assert event["run_id"] == launcher.request_run_id(event["data"]["request_id"])
    assert events[0]["data"]["claimed_by"] == "agent" and events[0]["data"]["base_commit"]
    assert set(schema.REQUEST_TYPES) <= pj.IGNORED_TYPES
    store_path = tmp_path / "agents" / "store.sqlite3"
    store_path.parent.mkdir()
    store = Store(store_path, SALT)
    try:
        store.append(h.events)
    finally:
        store.close()
    view = api.AgentsView(store_path, clock=lambda: NOW)
    view.load_launch_settings = lambda: launcher.load_settings(h.settings_path)
    answer = api.CollectorAnswer("ok", h.launcher.snapshot(), 200)
    served = api.launches(view, "off", answer, now=NOW)
    assert served["launches"] == [] and served["requests_on"] is True and served["settings"]["requests"] is True
    assert [(r["request_id"], r["brief"], r["claimed_session"], r["claimed_run_id"]) for r in served["requests"]] \
        == [(rid, BRIEF, SESSION, None)]  # the claimed session isn't on the board: no run named
    with view._lock:
        assert view._state.fed >= 3 and view._state.launches == {}
        assert launcher.request_run_id(rid) not in view._state.meta


def test_the_settings_view_says_when_an_off_is_not_locked(tmp_path):
    # second review L5: a signed approval can't be lowered without Hello; the UI says so while it still allows requests
    h = H(tmp_path)

    class View:
        load_launch_settings = staticmethod(lambda: launcher.load_settings(h.settings_path))

    def view():
        served = api._launch_settings_view(View(), "off")
        return served["requests"], served["requests_in_approval"]
    assert view() == (False, False)
    on(h)
    assert view() == (True, True)
    assert h.launcher.change_settings({"requests": False})[0] == 200
    assert view() == (False, True)  # off, but not locked: a hand edit could turn it back on without Hello
    assert h.change({"approve": "current"})[0] == 200  # the next Hello-approved change re-signs without requests
    assert view() == (False, False)
    doc = json.loads(h.settings_path.read_text())
    h.settings_path.write_text(json.dumps({**doc, "requests": True}))  # now a hand edit is not approved
    assert h.launcher.snapshot()["requests_on"] is False


def test_the_served_requests_are_rechecked_and_name_the_claimed_run_only_when_it_is_on_the_board():
    run_id = schema.make_run_id("claude-code", SESSION)
    state = api._State()
    state.meta[run_id] = {"kind": "claude-code", "project": None}
    good = {"request_id": str(uuid.uuid4()), "template_id": "implementer", "repo": "h:0123456789abcdef",
            "brief": BRIEF, "slot": 4, "model": "opus", "parent_launch": None, "claimed_session": SESSION,
            "created_at": "2026-11-20T10:00:00.000Z", "age_s": 12.5, "expires_in_s": 86000.0}
    bad = [{**good, "request_id": "x"}, {**good, "template_id": "../x"}, {**good, "repo": "r"}, "x", None]
    body = {"requests": [*bad[:2], good, {**good, "claimed_session": str(uuid.uuid4()), "brief": "../x"}]}
    items = api.b8c_request_items(body, "off", {"h:0123456789abcdef": "Work"}, state)
    assert [i["request_id"] for i in items] == [good["request_id"]]  # only the first three are read, two of them bad
    item = items[0]
    assert item["claimed_run_id"] == run_id and item["repo_name"] == "Work" and item["brief"] == BRIEF
    assert item["model"] == "opus" and item["slot"] == 4 and item["age_s"] == 12.5
    other = api.b8c_request_items({"requests": [{**good, "claimed_session": str(uuid.uuid4()), "brief": "../x",
                                                 "slot": 12}]}, "off", {}, state)[0]
    assert other["claimed_run_id"] is None and other["brief"] is None and other["slot"] is None
    hidden = api.b8c_request_items({"requests": [good]}, "full", {}, state)[0]
    assert hidden["brief"] is None and hidden["model"] is None
    assert api.b8c_request_items({"requests": [bad[2], bad[3], bad[4], good]}, "off", {}, state) == []  # max 3 read
    assert api.b8c_request_items(None, "off", {}, state) == [] and api.b8c_request_items({"requests": "x"}, "off", {},
                                                                                         state) == []


def test_the_server_shapes_for_a_request_s_prepare_and_a_dismissal():
    rid = str(uuid.uuid4())
    assert api.launch_request("prepare", {"request_id": rid, "privacy": "off"}) == {"request_id": rid, "privacy": "off"}
    assert api.launch_request("prepare", {"request_id": rid, "template_id": "smoke"}) is None
    assert api.launch_request("prepare", {"request_id": 5}) is None
    assert api.launch_request("requests_dismiss", {"all": True}) == {"all": True}
    assert api.launch_request("requests_dismiss", {"request_id": rid}) == {"request_id": rid}
    for bad in ({"all": False}, {"all": 1}, {"request_id": "x"}, {}, {"request_id": rid, "all": True}):
        assert api.launch_request("requests_dismiss", bad) is None
    ok = api.CollectorAnswer("ok", {"ok": True, "dismissed": 2}, 200)
    assert api.launch_reply(ok, "requests_dismiss") == (200, {"ok": True, "dismissed": 2})
    odd = api.CollectorAnswer("ok", {"ok": True, "dismissed": "9; drop"}, 200)
    assert api.launch_reply(odd, "requests_dismiss") == (200, {"ok": True, "dismissed": 0})


# --- b9b fix round: a wipe also clears the Launched list (the user's answer to open question 4, 2026-11-21) -----------------
def _wipe_world(h: H):
    """Pipeline A: implementer, a reviewer stopped by the user (a member of the pipeline but no ancestor of what runs),
    a reviewer that asked for changes, and its fix round running. Pipeline B: an ended implementer, nothing running.
    One ended and one running smoke launch, and a stdout leftover beside every ended record."""
    _, a_impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    _, a_stopped = step(h, "second-reviewer", parent=a_impl.launch_id, write=review("changes"), finish=False)
    assert h.launcher.stop({"launch_id": a_stopped.launch_id})[0] == 200
    h.launcher.tick()
    assert a_stopped.end_reason == "stopped"
    _, a_rev = step(h, "second-reviewer", parent=a_impl.launch_id, write=review("changes"))
    _, a_fix = step(h, "fix-round", parent=a_rev.launch_id, write=fix(), finish=False)
    _, b_impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 5}, write=implement)
    _, done = step(h, "smoke", model="haiku")
    _, going = step(h, "smoke", model="haiku", finish=False)
    for record in (a_impl, a_stopped, a_rev, b_impl, done):
        h.launcher._stdout_path(record.launch_id).write_bytes(b"planted output")
    return a_impl, a_stopped, a_rev, a_fix, b_impl, done, going


def _listed(h: H) -> set:
    return {item["launch_id"] for item in h.launcher.snapshot()["launches"]}


@pytest.mark.timeout(180)  # (review W4: seven launches over real git worktrees)
def test_a_wipe_clears_ended_launches_and_keeps_what_a_running_launch_needs(tmp_path):
    h = ph(tmp_path)
    a_impl, a_stopped, a_rev, a_fix, b_impl, done, going = _wipe_world(h)
    h.launcher.forget_history()
    kept = {a_impl.launch_id, a_stopped.launch_id, a_rev.launch_id, a_fix.launch_id, going.launch_id}
    assert _listed(h) == kept  # pipeline A whole (its fix round is running; the stopped reviewer too), the running smoke
    for record in (b_impl, done):  # the removed ones' leftovers are deleted (never read)
        assert not h.launcher._stdout_path(record.launch_id).exists()
    assert h.launcher._stdout_path(a_impl.launch_id).exists()  # a kept record's file is start()'s business, as before
    # the pipeline's own rules still read the whole pipeline: the reviewer already has its fix round ("at most once")
    status, body = h.prepare(template_id="fix-round", model="opus", params={}, parent_launch=a_rev.launch_id)
    assert (status, body["error"]) == (409, "step running")
    # and pipeline B is gone: its Next step is refused cleanly, never a 500
    status, body = h.prepare(template_id="second-reviewer", model="opus", params={}, parent_launch=b_impl.launch_id)
    assert (status, body["error"]) == (409, "unknown parent")
    # a restart: the same list, and nothing re-sent (the kept records are in the wiped set)
    h.events.clear()
    h2 = restart(h)
    assert _listed(h2) == kept
    assert not by_type(h2.events, "run.launched") and not by_type(h2.events, "launch.ended")
    # the running fix round ends normally after the restart, and its end is new history
    h2.jobs.finish(h2.record(a_fix.launch_id).pid, result(a_fix.session_id))
    h2.launcher.tick()
    assert [e["data"]["launch_id"] for e in by_type(h2.events, "launch.ended")] == [a_fix.launch_id]


@pytest.mark.timeout(180)
def test_a_second_wipe_after_everything_ended_clears_the_rest(tmp_path):
    h = ph(tmp_path)
    *_, a_fix, _b_impl, _done, going = _wipe_world(h)
    h.launcher.forget_history()
    for record in (a_fix, going):
        h.jobs.finish(h.record(record.launch_id).pid, result(record.session_id))
    h.launcher.tick()
    assert all(h.record(i).status == "ended" for i in _listed(h))
    h.launcher.forget_history()
    assert _listed(h) == set()
    assert restart(h).launcher.snapshot()["launches"] == []


def test_a_launch_prepared_before_a_wipe_keeps_what_it_follows_and_commits(tmp_path):
    """Review W1: a fix round prepared before the wipe and committed after it. The wipe keeps its pipeline (a prepared
    launch's links count as active), so it starts with its parent and implementer known, and its Next step works."""
    h = ph(tmp_path)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    _, rev = step(h, "second-reviewer", parent=impl.launch_id, write=review("changes"))
    status, prepared = h.prepare(template_id="fix-round", model="opus", params={}, parent_launch=rev.launch_id)
    assert status == 200, prepared
    h.launcher.forget_history()
    assert _listed(h) == {impl.launch_id, rev.launch_id}
    assert h.commit(prepared)[0] == 200
    fixer = h.record(prepared["launch_id"])
    fix()(Path(fixer.worktree), fixer)
    h.jobs.finish(h.jobs.spawned[-1]["pid"], result(fixer.session_id))
    h.launcher.tick()
    items = {i["launch_id"]: i for i in h.launcher.snapshot()["launches"]}
    assert items[fixer.launch_id]["next"] == {"template_id": "second-reviewer", "parent_launch": fixer.launch_id}
    assert h.prepare(template_id="second-reviewer", model="opus", params={}, parent_launch=fixer.launch_id)[0] == 200


def test_a_commit_whose_parent_was_cleared_since_the_prepare_is_refused(tmp_path):
    """Review W1: if the launch it follows is gone by the commit (the MAX_RECORDS pruning can still do it), the commit
    refuses with a fixed sentence and starts nothing."""
    h = ph(tmp_path)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    status, prepared = h.prepare(template_id="second-reviewer", model="opus", params={}, parent_launch=impl.launch_id)
    assert status == 200, prepared
    spawned = len(h.jobs.spawned)
    del h.launcher._records[impl.launch_id]
    status, body = h.commit(prepared)
    assert (status, body["error"]) == (409, "unknown parent") and len(h.jobs.spawned) == spawned
    assert prepared["launch_id"] not in h.launcher._records


def test_a_request_whose_parent_a_wipe_cleared_is_refused_at_approval_and_ends(tmp_path):
    h = ph(tmp_path)
    on(h)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    rid = asked(h, template="second-reviewer", parent_launch=impl.launch_id)
    h.launcher.forget_history()
    assert _listed(h) == set()
    status, body = prepare(h, rid)
    assert status == 409 and body == {"error": "unknown parent", "message": "The launch this request follows is no "
                                      "longer known (cleared by a wipe or pruned): ask again."}
    assert ended(h) == [(rid, "refused_at_approval")] and open_ids(h) == []
