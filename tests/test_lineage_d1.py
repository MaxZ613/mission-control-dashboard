"""Stage 5.2 D1: the lasting lineage store (core/agents/lineage.py, the writer in core/agents/loop_wiring.py) and the
loop-version id (docs/briefs/s5-2-d1-lineage.md). Synthetic state only: temp folders and the C5a fakes' runner, never a
real state file, store or loop repo."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid

import pytest

from core.agents import lineage as lg
from core.agents import loop_gates
from core.agents import loop_runner as lr
from loop_runner_fakes import PIN, START, Sim, commit, tree

REPO_A, REPO_B = "h:" + "a" * 16, "h:" + "b" * 16
NOW = 5_000_000.0
NR = lg.NOT_RECORDED


def vid(c: str, t: str | None) -> str:
    return lg.version_id(c, t)


def meta_for(run_id: str, repo: str, created: float, **extra) -> dict:
    return {"run_id": run_id, "repo_id": repo, "repo_path": "C:/canary/secret-folder/repo", "repo_name": "synthetic",
            "pin": "c" * 40, "pin_hash": PIN, "models": {"proposer": "sonnet", "eval": "haiku"},
            "template_version": "d" * 64, "loop_sha": "e" * 64, "created_wall": created, "ref_mirror": "ok",
            "mirror_expect": "0" * 40, "diffs": {}, "notes": {}, "seq": 0, "run_ended": True, "alert": False, **extra}


def saved(meta: dict, sim: Sim) -> dict:
    return json.loads(json.dumps({**meta, "runner": sim.runner.record(), "children": {}}, allow_nan=False))


def load_state(record):
    return lr.LoopRunner.load(record).s


def synthetic_state() -> dict:
    """DX (b)'s synthetic state: repo A run 1 (v5 start, v6 approved, v7 turned down), run 2 (from approved v6 through a
    new start commit; a candidate with run 1's v7 tree; one refused export), repo B run 3 (stopped in setup), repo A run
    4 (from the pin again; a candidate of new rules numbered 7 a third time), two versions only in the versions list."""
    u1, u2, u3, u4 = (str(uuid.UUID(int=n)) for n in (1, 2, 3, 4))
    s1 = Sim(run_id=u1)
    s1.setup()
    s1.candidate(1)
    s1.holdout(0.7)
    s1.send(lr.Decision(f"{u1}:card1", True))
    s1.candidate(2, dev=0.4)
    s1.send(lr.StopRequested())
    m1 = meta_for(u1, REPO_A, 100.0, diffs={commit(1): {"files": 1, "added": 3, "removed": 1},
                                            commit(2): {"files": 1, "added": 2, "removed": 2}})
    start2 = {"number": 6, "commit": commit(100), "tree_hash": tree(1)}
    s2 = Sim(run_id=u2, start=start2, known_versions=[{"number": 5, "tree_hash": START["tree_hash"]}])
    s2.setup(dev=0.6)
    s2.candidate(12, dev=0.4, tree_hash=tree(2))
    s2.end_proposer(13)
    s2.gates(tree(13), export_error=("harness", "refused at C:/canary/secret-folder/harness/x.md"))
    s2.send(lr.StopRequested())
    m2 = meta_for(u2, REPO_A, 200.0, start_ref=f"refs/heads/mc-loop/{u2}/start", start_commit=commit(100),
                  diffs={commit(12): {"files": 1, "added": 2, "removed": 2}})
    s3 = Sim(run_id=u3)
    s3.tick()
    s3.send(lr.StopRequested())
    m3 = meta_for(u3, REPO_B, 300.0)
    s4 = Sim(run_id=u4, known_versions=[{"number": 6, "tree_hash": tree(1)}])
    s4.setup()
    s4.candidate(40, dev=0.4)
    s4.send(lr.StopRequested())
    m4 = meta_for(u4, REPO_A, 400.0, diffs={commit(40): {"files": 1, "added": 1, "removed": 0}})
    versions = {REPO_A: [{"number": 3, "commit": commit(50), "tree_hash": tree(50)},
                         {"number": 4, "commit": commit(51), "tree_hash": tree(51)},
                         dict(START), {"number": 6, "commit": commit(1), "tree_hash": tree(1)}],
                REPO_B: [dict(START)]}
    return {"format": 1, "pins": {REPO_A: "c" * 40, REPO_B: "c" * 40}, "versions": versions, "looks": {},
            "runs": [saved(m1, s1), saved(m2, s2), saved(m3, s3), saved(m4, s4)]}


def migrated(doc=None, driver_shas=None):
    doc = doc or synthetic_state()
    events, report = lg.migrate(doc, NOW, driver_shas, load_runner=load_state)
    stores = {repo: lg.fold(lg.encode_events(ev)[0]) for repo, ev in events.items()}
    return doc, stores, report


# --- the chain: a broken chain or a bad line refuses the file ----------------------------------------------------------------
def _raw():
    _doc, _stores, _r = migrated()
    events, _ = lg.migrate(synthetic_state(), NOW, None, load_runner=load_state)
    return lg.encode_events(events[REPO_A])[0]


def test_a_written_file_folds_back_to_the_same_store():
    raw = _raw()
    store = lg.fold(raw)
    assert store.seq == raw.count(b"\n") and store.entries
    again, _s, _h = lg.encode_events(store.events)
    assert again == raw  # the fold keeps every event, so re-encoding gives the same bytes


def test_an_edited_line_breaks_the_chain_and_refuses_the_file():
    lines = _raw().split(b"\n")
    doc = json.loads(lines[1])
    doc["data"]["appearance"]["number"] = 99 if "appearance" in doc["data"] else 1
    lines[1] = lg.canonical(doc)  # still a valid line on its own, but its hash no longer matches the next line's prev
    with pytest.raises(lg.LineageError, match="chain"):
        lg.fold(b"\n".join(lines))


def test_a_removed_line_refuses_the_file():
    lines = _raw().split(b"\n")
    with pytest.raises(lg.LineageError):
        lg.fold(b"\n".join(lines[:1] + lines[2:]))


def test_lines_out_of_order_refuse_the_file():
    lines = _raw().split(b"\n")
    lines[0], lines[1] = lines[1], lines[0]
    with pytest.raises(lg.LineageError):
        lg.fold(b"\n".join(lines))


@pytest.mark.parametrize("bad", [b"not json", b"{}", b'{"at":1.0,"data":{},"prev":"0","seq":1,"type":"x"}',
                                 b'{"seq": 1}', "\u00e9".encode()])
def test_a_bad_line_refuses_the_file(bad):
    raw = _raw()
    with pytest.raises(lg.LineageError):
        lg.fold(raw + bad + b"\n")
    with pytest.raises(lg.LineageError):
        lg.fold(bad + b"\n" + raw)


def test_a_write_cut_short_refuses_the_file():
    raw = _raw()
    with pytest.raises(lg.LineageError, match="middle of a line"):
        lg.fold(raw[:-20])


def test_a_line_that_is_not_canonical_refuses_the_file():
    first = _raw().split(b"\n")[0]
    assert lg.fold(first + b"\n").seq == 1  # the first line alone folds (its prev is the genesis hash)
    spaced = json.dumps(json.loads(first), indent=1).replace("\n", "").encode()  # same data, same chain, other bytes
    with pytest.raises(lg.LineageError):
        lg.fold(spaced + b"\n")


@pytest.mark.parametrize("field,value", [
    ("repo_path", "C:/Users/someone/secret"), ("reason", "It broke the rule 'my private check'"),
])
def test_a_line_carrying_text_is_refused_even_with_a_good_chain(field, value):
    store = lg.fold(_raw())
    etype, at, data = next(e for e in store.events if e[0] == "appearance.added")
    planted = copy.deepcopy(data)
    planted["appearance"][field] = value
    with pytest.raises(lg.LineageError):
        lg.encode_events([*store.events, (etype, at, planted)])
    # and a file holding it (written around the check) is refused on load
    raw = lg.encode_events(store.events)[0]
    last = lg.chain_hash(raw.split(b"\n")[-2])
    line = lg.canonical({"at": at, "data": planted, "prev": last, "seq": store.seq + 1, "type": etype})
    with pytest.raises(lg.LineageError):
        lg.fold(raw + line + b"\n")


def test_an_entry_whose_id_is_not_its_commit_and_tree_is_refused():
    data = {"id": vid(commit(1), tree(2)), "commit": commit(1), "tree_hash": tree(1), "rules_id": tree(1),
            "made_from": None, "parent_id": None, "source": "run", "state": "candidate", "decision": None,
            "was_active": False, "edit": None, "first_seen": None}
    with pytest.raises(lg.LineageError):
        lg.encode_events([("entry.created", NOW, data)])


def test_an_archived_line_is_only_allowed_first():
    head = ("archived", NOW, {"archives": [{"file": "a" * 16 + ".archive-1.jsonl", "count": 2}], "archived_count": 2,
                              "max_number": 9})
    store = lg.fold(lg.encode_events([head])[0])
    assert store.archived_count == 2 and store.next_number() == 10
    events = lg.fold(_raw()).events
    with pytest.raises(lg.LineageError):
        lg.encode_events([*events, head])


# --- the migration: DX's 13 checks, a refused run, counts only ---------------------------------------------------------------
def test_migration_dx_checks():
    doc, stores, report = migrated()
    a = stores[REPO_A].entries
    start1 = a[vid(START["commit"], START["tree_hash"])]
    start2 = a[vid(commit(100), tree(1))]
    v6 = a[vid(commit(1), tree(1))]
    # 1. run 1 and run 4 share one start entry (two appearances)
    assert len(start1["appearances"]) == 2
    # 2. run 2's start is its own id, made from approved v6
    assert start2["made_from"] == v6["id"]
    # 3. run 1's v7 and run 2's v7 are two ids with one tree (one same-rules group)
    assert len([e for e in a.values() if e["tree_hash"] == tree(2)]) == 2
    assert {"rules_id": tree(2), "ids": [vid(commit(2), tree(2)), vid(commit(12), tree(2))]} in stores[REPO_A].same_rules()
    # 4. the pruned v3 and v4 are kept as versions-list-only entries
    pruned = [e for e in a.values() if e["source"] == "versions_list"]
    assert sorted(e["appearances"][0]["number"] for e in pruned) == [3, 4]
    # 5. no migrated appearance has a loop-version id when driver.md's hash is not known
    assert all(ap["loop_version_id"] is None for e in a.values() for ap in e["appearances"])
    # 6. with driver.md's hashes, every run appearance gets an lv1 id
    _d, with_driver, _r = migrated(doc, {r["run_id"]: "f" * 64 for r in doc["runs"]})
    run_aps = [ap for st in with_driver.values() for e in st.entries.values() for ap in e["appearances"]
               if ap["run_id"] != NR]
    assert run_aps and all(ap["loop_version_id"].startswith("lv1:") for ap in run_aps)
    # 7. repo A: approved v6 is the one active entry (run 4 from the pin moved nothing)
    assert [e["id"] for e in a.values() if e["state"] == "active"] == [v6["id"]] and stores[REPO_A].active == v6["id"]
    # 8. repo B: nothing was ever approved, so no active entry (counted)
    assert stores[REPO_B].active is None
    assert report["repos with no approved version in a kept run (active: not recorded)"] == 1
    # 9. approved v6 was active; the pin start v5 never was
    assert v6["was_active"] is True and start1["was_active"] is False
    # 10. the pruned v3 and v4 keep was_active not recorded
    assert all(e["was_active"] == NR for e in pruned)
    # 11. one real collision (v7: two rule sets) and the by-design shared number (v6: one rule set)
    assert report["number collisions (one number, different rules)"] == 1
    sixes = {e["rules_id"] for e in a.values() if any(ap["number"] == 6 for ap in e["appearances"])}
    assert len([e for e in a.values() if any(ap["number"] == 6 for ap in e["appearances"])]) == 2 and len(sixes) == 1
    # 12. no mirror_target in the synthetic state (real saved state never keeps one)
    assert all("mirror_target" not in r for r in doc["runs"])
    # 13. no path (and no export message) anywhere in the lineage
    text = json.dumps([st.events for st in stores.values()])
    assert "canary" not in text and "secret-folder" not in text and "refused at" not in text
    assert report["entries"] == 10 and report["appearances"] == 9 and report["entries from pruned runs (number, commit, tree only)"] == 2
    assert report["versions with no tree hash (export refused)"] == 1


def test_migration_counts_a_run_the_strict_loader_refuses_and_guesses_nothing():
    doc = synthetic_state()
    broken = copy.deepcopy(doc["runs"][0])
    broken["runner"]["versions"]["5"]["status"] = "made_up"
    broken["run_id"] = broken["runner"]["run"]["run_id"] = str(uuid.UUID(int=9))
    doc["runs"].append(broken)
    _d, stores, report = migrated(doc)
    assert report["runs refused by the strict loader"] == 1 and report["runs read"] == 5
    assert not any(ap["run_id"] == broken["run_id"] for st in stores.values() for e in st.entries.values()
                   for ap in e["appearances"])


def test_migration_marks_never_recorded_fields_and_never_takes_active_from_mirror_target():
    doc = synthetic_state()
    doc["runs"][3]["mirror_target"] = commit(40)  # a transient field, set only while the ref moved
    _d, stores, report = migrated(doc)
    a = stores[REPO_A]
    assert a.active == vid(commit(1), tree(1))
    v6 = a.entries[a.active]
    ap = v6["appearances"][0]
    assert ap["seeds"] == {"eval": NR, "start_id": vid(START["commit"], START["tree_hash"]), "writer": lg.WRITER_SEED}
    assert report["not-recorded fields"] > 0
    refused = a.entries[vid(commit(13), None)]
    assert refused["edit"] == NR and refused["tree_hash"] is None and refused["rules_id"] is None


def test_made_from_prefers_the_version_that_was_active():
    entries = {
        vid(commit(1), tree(1)): {"id": vid(commit(1), tree(1)), "rules_id": tree(1), "was_active": False,
                                  "source": "run", "created_seq": 1},
        vid(commit(2), tree(1)): {"id": vid(commit(2), tree(1)), "rules_id": tree(1), "was_active": True,
                                  "source": "run", "created_seq": 2},
        vid(commit(3), tree(1)): {"id": vid(commit(3), tree(1)), "rules_id": tree(1), "was_active": NR,
                                  "source": "versions_list", "created_seq": 0},
    }
    assert lg._made_from(entries, vid(commit(9), tree(1)), tree(1)) == vid(commit(2), tree(1))
    del entries[vid(commit(2), tree(1))]
    assert lg._made_from(entries, vid(commit(9), tree(1)), tree(1)) == vid(commit(1), tree(1))  # a run's over the list
    assert lg._made_from(entries, vid(commit(9), tree(7)), tree(7)) == NR


# --- the loop-version id ---------------------------------------------------------------------------------------------------
def lv_base() -> dict:
    return {"proposer_template": "d" * 64, "driver_sha256": "f" * 64, "sim_format": 0, "best_of": 2, "iterations": 5,
            "cost_cap_usd": 8.0, "loop_wall_s": 14400, "plateau": 3, "repeats": 1, "writer_model": "sonnet",
            "eval_model": "haiku", "outer_rules": loop_gates.OUTER_RULES_VERSION}


def test_the_loop_version_id_is_the_canonical_hash_of_exactly_the_twelve_fields():
    fields = lv_base()
    assert set(fields) == set(lg.LV_FIELDS) and len(lg.LV_FIELDS) == 12
    canon = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    assert lg.loop_version_id(fields) == "lv1:" + hashlib.sha256(canon.encode()).hexdigest()
    assert lg.loop_version_id(dict(reversed(list(fields.items())))) == lg.loop_version_id(fields)  # order-free


@pytest.mark.parametrize("name", lg.LV_FIELDS)
def test_each_loop_version_field_changes_the_id(name):
    fields = lv_base()
    other = dict(fields)
    value = fields[name]
    other[name] = value + 1 if isinstance(value, (int, float)) else ("e" * 64 if len(value) == 64 else value + "x")
    assert lg.loop_version_id(other) != lg.loop_version_id(fields)


def test_the_pin_hash_and_loop_sha_are_beside_the_id_not_in_it():
    meta = meta_for("r", REPO_A, 1.0)
    run = {"best_of": 2, "iterations": 5, "cost_cap_usd": 8.0, "loop_wall_s": 14400, "plateau": 3, "repeats": 1,
           "pin_hash": PIN}
    one = lg.loop_version_id(lg.lv_fields(meta, run, "f" * 64))
    two = lg.loop_version_id(lg.lv_fields({**meta, "pin_hash": "9" * 64, "loop_sha": "8" * 64}, {**run, "pin_hash": "9" * 64},
                                          "f" * 64))
    assert one == two and one.startswith("lv1:")
    assert set(lg.lv_fields(meta, run, None)) == set(lg.LV_FIELDS)
    assert lg.lv_fields(meta, run, "f" * 64)["outer_rules"] == loop_gates.OUTER_RULES_VERSION == 3  # 5.2 D4 bumped it (2), D6 (3)


@pytest.mark.parametrize("change", ["missing", "extra", "none", "not_recorded", "nested"])
def test_an_unknown_field_gives_no_id(change):
    fields = lv_base()
    if change == "missing":
        del fields["repeats"]
    elif change == "extra":
        fields["pin_hash"] = PIN
    elif change == "none":
        fields["driver_sha256"] = None
    elif change == "not_recorded":
        fields["proposer_template"] = NR
    else:
        fields["best_of"] = [2]
    assert lg.loop_version_id(fields) is None


# --- the live sync: merge, numbers, active ----------------------------------------------------------------------------------
def synced(store, meta, sim, now=NOW):
    events = lg.plan_sync(store, meta, sim.runner.record(), now)
    raw, seq, last = lg.to_append(store, events)
    lg.advance(store, events, seq, last)
    return events


def went_live(store, version_id, action="go_live"):
    """5.2 D3: the promotion line a go-live (or revert) writes after Hello; an approval alone moves nothing."""
    events = [("promotion", NOW, {"action": action, "id": version_id, "active": store.active,
                                  "purpose": lg.SIGNED_UNDER[action], "shadow": None})]
    raw, seq, last = lg.to_append(store, events)
    lg.advance(store, events, seq, last)
    return events


def test_sync_is_idempotent_and_follows_status_changes():
    store = lg.Store()
    sim = Sim(run_id="r1")
    sim.setup()
    meta = meta_for("r1", REPO_A, 10.0)
    assert [e[0] for e in synced(store, meta, sim)] == ["entry.created", "appearance.added"]
    assert synced(store, meta, sim) == []  # nothing changed: nothing written
    sim.candidate(1)
    first = synced(store, meta, sim)
    assert [e[0] for e in first] == ["entry.created", "appearance.added"]
    assert store.entries[vid(commit(1), tree(1))]["state"] == "candidate"
    sim.holdout(0.7)
    changed = synced(store, meta, sim)  # carded: a status change, the state stays candidate
    assert [e[0] for e in changed] == ["state.changed"]
    sim.send(lr.Decision("r1:card1", True))
    approved = synced(store, meta, sim)
    entry = store.entries[vid(commit(1), tree(1))]
    # 5.2 D3: an approval keeps the version approved (the run builds on it); only a go-live makes it active
    assert entry["state"] == "approved" and entry["was_active"] is False and entry["decision"] == "user"
    assert store.active is None and [e[2]["state"] for e in approved] == ["approved"]
    went_live(store, entry["id"])
    assert entry["state"] == "active" and entry["was_active"] is True and store.active == entry["id"]
    assert synced(store, meta, sim) == []  # the run's record says approved: a sync never lowers a live version
    assert entry["state"] == "active"
    ap = entry["appearances"][0]
    assert ap["status"] == "approved" and ap["scores"]["holdout"] == pytest.approx(0.7)
    assert ap["unseen_looks"] == sim.s["cards"][0]["looks"] == 2  # the setup's look and this card's
    assert any(g["gate"] == "noise_floor" and g["numbers"] and "bar" in g["numbers"] for g in ap["gates"])
    # a fresh fold of what was written gives the same store
    again = lg.fold(lg.encode_events(store.events)[0])
    assert again.entries == store.entries and again.active == store.active


def test_a_newer_go_live_retires_the_old_active_and_an_older_run_never_takes_it_back():
    store = lg.Store()
    old = Sim(run_id="old")
    old.setup()
    old.candidate(1)
    old.holdout(0.7)
    old.send(lr.Decision("old:card1", True))
    synced(store, meta_for("old", REPO_A, 10.0), old)
    went_live(store, vid(commit(1), tree(1)))
    new = Sim(run_id="new", start={"number": 6, "commit": commit(1), "tree_hash": tree(1)})
    new.setup(dev=0.6)
    new.candidate(2, train=0.7, dev=0.7)
    new.holdout(0.9)
    new.send(lr.Decision("new:card1", True))
    synced(store, meta_for("new", REPO_A, 20.0), new)
    v6, v7 = store.entries[vid(commit(1), tree(1))], store.entries[vid(commit(2), tree(2))]
    assert store.active == v6["id"] and v7["state"] == "approved"  # the approval alone moves nothing
    went_live(store, v7["id"])
    assert store.active == v7["id"] and v6["state"] == "retired" and v6["was_active"] is True
    # the older run synced again (a restart): its approval is older than the store's active one
    stale = lg.plan_sync(store, meta_for("old", REPO_A, 10.0), old.runner.record(), NOW)
    assert stale == [] and store.active == v7["id"]


def test_one_id_in_two_runs_is_one_entry_with_two_appearances():
    store = lg.Store()
    for run_id, created in (("p1", 1.0), ("p2", 2.0)):
        sim = Sim(run_id=run_id)  # both start from the same pin commit
        sim.setup()
        synced(store, meta_for(run_id, REPO_A, created), sim)
    start = store.entries[vid(START["commit"], START["tree_hash"])]
    assert len(store.entries) == 1 and [a["run_id"] for a in start["appearances"]] == ["p1", "p2"]
    assert start["state"] == "retired" and start["decision"] is None and start["made_from"] is None


def test_a_start_made_from_the_approved_version_records_made_from_and_shares_the_rules():
    store = lg.Store()
    one = Sim(run_id="one")
    one.setup()
    one.candidate(1)
    one.holdout(0.7)
    one.send(lr.Decision("one:card1", True))
    synced(store, meta_for("one", REPO_A, 1.0), one)
    went_live(store, vid(commit(1), tree(1)))
    two = Sim(run_id="two", start={"number": 6, "commit": commit(100), "tree_hash": tree(1)})
    two.setup(dev=0.6)
    synced(store, meta_for("two", REPO_A, 2.0, start_commit=commit(100),
                           start_ref="refs/heads/mc-loop/two/start"), two)
    made = store.entries[vid(commit(100), tree(1))]
    assert made["made_from"] == vid(commit(1), tree(1))
    assert {"rules_id": tree(1), "ids": [vid(commit(1), tree(1)), made["id"]]} in store.same_rules()
    assert store.active == vid(commit(1), tree(1))  # a start moves nothing


def test_numbers_come_from_the_store_and_are_unique_per_repo():
    store = lg.Store()
    one = Sim(run_id="one")
    one.setup()
    one.candidate(1, dev=0.4)  # v6 turned down
    synced(store, meta_for("one", REPO_A, 1.0), one)
    assert store.next_number() == 7
    # the next run's candidates start past every number the store knows (number_floor)
    two = Sim(run_id="two", number_floor=store.next_number())
    two.setup()
    two.candidate(2, dev=0.4)
    synced(store, meta_for("two", REPO_A, 2.0), two)
    numbers = [a["number"] for e in store.entries.values() for a in e["appearances"]]
    assert sorted(numbers) == [5, 5, 6, 7]  # the shared start (one id), then v6 and v7: no number names two versions
    by_number = {}
    for e in store.entries.values():
        for a in e["appearances"]:
            by_number.setdefault(a["number"], set()).add(e["id"])
    assert all(len(ids) == 1 for ids in by_number.values())


# --- the cap ---------------------------------------------------------------------------------------------------------------
def _entry(i: int, state: str):
    c, t = commit(1000 + i), tree(1000 + i)
    if state == "active":  # never created active: approved, then a set-active line (the fold's rule)
        return [*_entry(i, "approved")[:1], ("state.changed", NOW + i, {
            "id": vid(c, t), "state": "active", "decision": None, "was_active": True, "run_id": "r", "number": None,
            "appearance": None, "active_created": None}), _entry(i, "approved")[1]]
    return [("entry.created", NOW + i, {"id": vid(c, t), "commit": c, "tree_hash": t, "rules_id": t, "made_from": None,
                                         "parent_id": None, "source": "run", "state": state,
                                         "decision": "gate" if state == "rejected" else None,
                                         "was_active": state in ("active", "retired"), "edit": None,
                                         "first_seen": NOW + i}),
            ("appearance.added", NOW + i, {"id": vid(c, t), "appearance": {
                "run_id": "r", "number": 10 + i, "iteration": 1, "status": "turned_down" if state == "rejected" else "start",
                "parent_id": None, "scores": {"train": None, "dev": None, "holdout": None}, "judgement": None,
                "gates": [], "cost_usd": 0.0, "unseen_looks": None,
                "seeds": {"eval": NR, "start_id": NR, "writer": lg.WRITER_SEED}, "loop_version_id": None,
                "pin_hash": PIN, "loop_sha": None, "proposed_at": NOW + i, "decided_at": None}})]


def _capped_store(states):
    events = [ev for i, s in enumerate(states) for ev in _entry(i, s)]
    return lg.fold(lg.encode_events(events)[0])


def test_the_cap_archives_rejected_first_then_retired_and_never_the_protected_states():
    states = ["retired", "rejected", "active", "approved", "candidate", "rejected", "retired", "rejected"]
    store = _capped_store(states)
    ids = list(store.entries)
    assert lg.archive_plan(store, (), cap=8) == []
    assert lg.archive_plan(store, (), cap=6) == [ids[1], ids[5]]  # the two oldest rejected
    assert lg.archive_plan(store, (), cap=4) == [ids[1], ids[5], ids[7], ids[0]]  # then the oldest retired
    assert lg.archive_plan(store, {ids[1]}, cap=6) == [ids[5], ids[7]]  # a protected one (a card, a live run) stays
    everything = lg.archive_plan(store, (), cap=0)
    assert set(everything) == {ids[i] for i, s in enumerate(states) if s in ("rejected", "retired")}
    assert not {ids[2], ids[3], ids[4]} & set(everything)  # active, approved and candidate never go


def test_compact_moves_the_lines_and_the_live_file_names_each_archive():
    store = _capped_store(["rejected", "rejected", "retired", "candidate"])
    ids = list(store.entries)
    archive, live = lg.compact(store, ids[:2], "a" * 16 + ".archive-1.jsonl", NOW)
    moved, kept = lg.fold(archive), lg.fold(live)
    assert set(moved.entries) == set(ids[:2]) and set(kept.entries) == set(ids[2:])
    assert kept.archives == [{"file": "a" * 16 + ".archive-1.jsonl", "count": 2}] and kept.archived_count == 2
    assert kept.next_number() == store.next_number()  # archived numbers are never given out again
    again = lg.fold(lg.compact(kept, [ids[2]], "a" * 16 + ".archive-2.jsonl", NOW)[1])
    assert [a["count"] for a in again.archives] == [2, 1] and again.archived_count == 3 and set(again.entries) == {ids[3]}


# =====================================================================================================================
# The writer in the wiring: real launcher state in temp folders (tests/loop_wiring_harness.py), synthetic runs
# =====================================================================================================================
from pathlib import Path  # noqa: E402

from core.agents import api as agents_api  # noqa: E402
from core.agents import launcher, loop_wiring  # noqa: E402
from loop_wiring_harness import LH, add_rule, state_doc  # noqa: E402

CANARIES = ("canary", "secret-folder", "refused at", "my private check")


@pytest.fixture
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


def lv_meta(run_id: str, repo: str, created: float, **extra) -> dict:
    meta = meta_for(run_id, repo, created, **extra)
    meta["driver_sha256"] = "f" * 64
    return meta


def synthetic_run(run_id: str, repo: str, created: float, i: int, *, approve=False, **sim_over) -> loop_wiring.LoopRun:
    """One stopped run made by the C5a fakes: its start and one candidate (approved or turned down)."""
    sim = Sim(run_id=run_id, **sim_over)
    sim.setup()
    sim.candidate(i, dev=0.6 if approve else 0.4)
    if approve:
        sim.holdout(0.7)
        sim.send(lr.Decision(f"{run_id}:card1", True))
    sim.send(lr.StopRequested())
    meta = lv_meta(run_id, repo, created, diffs={commit(i): {"files": 1, "added": 2, "removed": 0}})
    run = loop_wiring.LoopRun(meta, sim.runner)
    meta["loop_version_id"] = lg.loop_version_id(lg.lv_fields(meta, sim.s["run"], "f" * 64))
    return run


def on_disk(h: LH, repo: str) -> lg.Store:
    return lg.fold(h.wiring._lineage_path(repo).read_bytes())


def add_runs(h: LH, runs) -> None:
    for run in runs:
        h.wiring.runs[run.run_id] = run
        h.wiring._save(run)


def test_done_when_2_prune_past_max_runs_kept_keeps_every_entry_and_its_loop_version_id(tmp_path, _temp_home):
    h = LH(tmp_path)
    runs = [synthetic_run(str(uuid.UUID(int=100 + n)), REPO_A, 1000.0 + n, 1000 + n)
            for n in range(loop_wiring.MAX_RUNS_KEPT + 5)]
    add_runs(h, runs)
    before = on_disk(h, REPO_A)
    ids_before = set(before.entries)
    lv_before = {(a["run_id"], a["number"]): a["loop_version_id"] for e in before.entries.values() for a in e["appearances"]}
    assert len(ids_before) == loop_wiring.MAX_RUNS_KEPT + 5 + 1  # one shared start, one candidate per run
    assert all(v and v.startswith("lv1:") for v in lv_before.values())
    h.wiring._save(None)  # dump() prunes the oldest stopped runs past MAX_RUNS_KEPT
    assert len(h.wiring.runs) == loop_wiring.MAX_RUNS_KEPT
    after = on_disk(h, REPO_A)
    assert set(after.entries) == ids_before  # every entry and id is still there
    assert {(a["run_id"], a["number"]): a["loop_version_id"] for e in after.entries.values()
            for a in e["appearances"]} == lv_before  # and every loop-version id
    # a new collector reads the same history (the pruned runs are gone from the state, not from the lineage)
    h2 = LH(tmp_path)
    assert {e["id"] for e in h2.wiring.lineage({"repo": REPO_A, "privacy": "full"})["entries"]} == ids_before


def test_a_write_failure_leaves_the_run_working_and_shows_history_incomplete(tmp_path, _temp_home, monkeypatch):
    h = LH(tmp_path)

    def refuse(_path, _data):
        raise OSError("disk full")
    monkeypatch.setattr(h.wiring, "_lineage_append", refuse)
    run_id = h.start_loop()
    h.drive(run_id)  # the loop runs to its card although no history line could be written
    assert h.run(run_id).runner.pending_card() is not None
    assert h.wiring.counts["lineage_errors"] > 0
    detail = h.wiring.detail({"run_id": run_id, "privacy": "full"})
    assert detail["lineage"] == {"readable": True, "history_incomplete": True}
    assert h.wiring.lineage({"repo": h.repo_id})["history_incomplete"] is True
    # once writes work again, the next save writes what was missed (the sync is planned from the run's record)
    monkeypatch.undo()
    h.wiring._save(h.run(run_id))
    store = on_disk(h, h.repo_id)
    assert {a["number"] for e in store.entries.values() for a in e["appearances"]} == \
        {int(k) for k in h.run(run_id).runner.s["versions"]}


def test_a_live_run_writes_its_versions_and_numbers_come_from_the_lineage(tmp_path, _temp_home):
    h = LH(tmp_path)
    first = h.start_loop()
    h.drive(first)
    h.decide(first, approve_it=False)  # turned down by the user: in 5.1 the next run numbered its candidate the same
    if not h.run(first).stopped():
        h.wiring.stop({"run_id": first})
    h.drive(first, until=lambda: h.run(first).stopped())
    s0 = h.run(first).runner.s["run"]["start"]["number"]
    store = on_disk(h, h.repo_id)
    assert {a["number"] for e in store.entries.values() for a in e["appearances"]} == {s0, s0 + 1}
    rejected = next(e for e in store.entries.values() if e["state"] == "rejected")
    assert rejected["decision"] == "user"
    meta = h.run(first).meta
    assert meta["loop_version_id"].startswith("lv1:") and len(meta["driver_sha256"]) == 64
    assert all(a["loop_version_id"] == meta["loop_version_id"] for e in store.entries.values() for a in e["appearances"])
    second = h.start_loop()
    run = h.run(second).runner.s["run"]
    assert run["start"]["number"] == s0 and run["number_floor"] == s0 + 2  # the same tree keeps its number; then past
    h.drive(second)
    assert sorted(int(k) for k in h.run(second).runner.s["versions"]) == [s0, s0 + 2]
    by_number = {}
    for e in on_disk(h, h.repo_id).entries.values():
        for a in e["appearances"]:
            by_number.setdefault(a["number"], set()).add(e["id"])
    assert all(len(ids) == 1 for ids in by_number.values())  # one number names one version


def test_the_active_version_follows_the_dashboards_record_never_the_ref(tmp_path, _temp_home):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.approve_and_go_live(run_id)
    store = on_disk(h, h.repo_id)
    approved = h.run(run_id).runner._version(2)
    assert store.active == lg.version_id(approved["commit"], approved["tree_hash"])
    # an agent moves the ref (the mirror): the record, not the ref, stays the source
    from loop_wiring_harness import git
    start = h.run(run_id).runner.s["run"]["start"]["commit"]
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, start)
    h.run(run_id).meta["mirror_target"] = start
    h.wiring._save(h.run(run_id))
    assert on_disk(h, h.repo_id).active == store.active


def test_the_migration_runs_once_from_a_copy_and_writes_counts_only(tmp_path, _temp_home):
    h = LH(tmp_path, start=False)
    doc = synthetic_state()
    state = {"version": 1, "records": [], "last_versions": {}, "last_repos": None, "requests": [], "wiped": [],
             "loops": doc}
    raw = json.dumps(state, separators=(",", ":"), sort_keys=True).encode()
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), raw)
    h.launcher.start()
    copy_path = h.launcher._state_path().with_name("launches.json.pre-lineage")
    assert copy_path.read_bytes() == raw  # the old file is kept, as it was
    for repo in (REPO_A, REPO_B):
        assert h.wiring._lineage_path(repo).is_file()
        report = json.loads(h.wiring._lineage_path(repo, loop_wiring.MIGRATED_SUFFIX).read_text())
        flat = json.dumps(report)
        assert all(isinstance(v, int) for part in ("repo", "all") for v in report[part].values())
        assert not any(c in flat for c in CANARIES)
    a = on_disk(h, REPO_A)
    assert len(a.entries) == 9 and a.active == vid(commit(1), tree(1))
    assert h.wiring.counts["lineage_migrated"] == 2
    # a second start: files exist, so nothing is migrated again (and nothing rewritten)
    before = h.wiring._lineage_path(REPO_A).read_bytes()
    h2 = LH(tmp_path)
    assert h2.wiring.counts["lineage_migrated"] == 0 and h2.wiring._lineage_path(REPO_A).read_bytes() == before


def test_a_refused_file_is_never_rewritten_and_the_routes_say_so(tmp_path, _temp_home):
    h = LH(tmp_path)
    add_runs(h, [synthetic_run(str(uuid.UUID(int=7)), REPO_A, 1.0, 70)])
    path = h.wiring._lineage_path(REPO_A)
    broken = path.read_bytes().replace(b'"state":"rejected"', b'"state":"approved"', 1)
    path.write_bytes(broken)
    h2 = LH(tmp_path)
    add_runs(h2, [synthetic_run(str(uuid.UUID(int=8)), REPO_A, 2.0, 80)])
    assert path.read_bytes() == broken  # nothing appended to, nothing rewritten
    answer = h2.wiring.lineage({"repo": REPO_A, "privacy": "off"})
    assert answer["readable"] is False and answer["entries"] == [] and h2.wiring.counts["lineage_refused"] == 1
    timeline = h2.wiring.timeline({"privacy": "off"})
    assert next(x for x in timeline["loops"] if x["repo"] == REPO_A)["readable"] is False


def archived_ids(h: LH, store: lg.Store) -> set:
    return {i for a in store.archives for i in lg.fold((h.wiring._lineage_dir() / a["file"]).read_bytes()).entries}


def archived_numbers(h: LH, store: lg.Store) -> list:
    return [x["number"] for a in store.archives
            for e in lg.fold((h.wiring._lineage_dir() / a["file"]).read_bytes()).entries.values()
            for x in e["appearances"]]


def test_the_cap_archives_only_pruned_runs_versions_and_they_never_come_back(tmp_path, _temp_home, monkeypatch):
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 2)
    h = LH(tmp_path)
    h.wiring.lineage_cap = 3
    add_runs(h, [synthetic_run(str(uuid.UUID(int=200 + n)), REPO_A, 10.0 + n, 2000 + n) for n in range(6)])
    store = on_disk(h, REPO_A)
    gone = archived_ids(h, store)
    assert len(store.entries) == 3 and store.archived_count == 4 == len(gone)  # the start and the 2 kept runs' versions
    assert store.archives[0]["file"] == REPO_A[2:] + ".archive-1.jsonl"
    assert gone == {lg.version_id(commit(2000 + n), tree(2000 + n)) for n in range(4)}  # the pruned runs' only
    assert store.next_number() > max(archived_numbers(h, store))
    # review 1: a restart syncs every kept run again; no archived version comes back into the live file
    h2 = LH(tmp_path)
    h2.wiring.lineage_cap = 3
    again = on_disk(h2, REPO_A)
    assert set(again.entries) == set(store.entries) and not gone & set(again.entries)
    # a live run's version is never archived, even past the cap
    live_id = str(uuid.UUID(int=999))
    live = Sim(run_id=live_id)
    live.setup()
    live.candidate(3000, dev=0.4)
    run = loop_wiring.LoopRun(lv_meta(live_id, REPO_A, 99.0), live.runner)
    assert not run.stopped()
    h2.wiring.runs[run.run_id] = run
    h2.wiring._save(run)
    final = on_disk(h2, REPO_A)
    assert lg.version_id(commit(3000), tree(3000)) in final.entries
    assert lg.version_id(commit(3000), tree(3000)) not in archived_ids(h2, final)


def test_a_restart_right_after_a_compaction_is_not_history_incomplete(tmp_path, _temp_home, monkeypatch):
    """5.2 FX1 (D9 E-M1): a save crosses the cap and the live file is rewritten from seq 1; the collector stops before any
    later save (a run stopped on that save, then the nightly restart). The next start must not read the file as behind
    the head the state file holds: the state is saved at once after the compaction. Control: no compaction."""
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 2)
    h = LH(tmp_path)
    h.wiring.lineage_cap = 3
    add_runs(h, [synthetic_run(str(uuid.UUID(int=200 + n)), REPO_A, 10.0 + n, 2000 + n) for n in range(6)])
    store = on_disk(h, REPO_A)
    assert store.archived_count > 0
    h2 = LH(tmp_path)  # no further state save: the collector restarts now
    h2.wiring.lineage_cap = 3
    assert h2.wiring._lineage_flags(REPO_A)["history_incomplete"] is False
    assert not (h2.wiring._lineage_dir() / f"{REPO_A[2:]}.incomplete").exists()
    control = LH(tmp_path / "control")
    add_runs(control, [synthetic_run(str(uuid.UUID(int=200 + n)), REPO_A, 10.0 + n, 2000 + n) for n in range(6)])
    assert on_disk(control, REPO_A).archived_count == 0
    assert LH(tmp_path / "control").wiring._lineage_flags(REPO_A)["history_incomplete"] is False


def test_a_failed_save_after_a_compaction_is_counted_and_breaks_nothing(tmp_path, _temp_home, monkeypatch):
    """5.2 FX1: the at-once save after a compaction can fail (a full disk): the run goes on, the error is counted, and the
    next good save writes the head (no history-incomplete mark is made by the failure itself)."""
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 2)
    h = LH(tmp_path)
    h.wiring.lineage_cap = 3
    real_save, real_cap = h.launcher._save_state, h.wiring._lineage_cap
    full = {"once": False, "failed": 0}

    def cap(repo_id, store):  # the save right after a compaction meets a full disk
        archived = real_cap(repo_id, store)
        full["once"] = full["once"] or archived
        return archived

    def save():
        if full["once"]:
            full["once"] = False
            full["failed"] += 1
            raise OSError("No space left on device")
        return real_save()
    monkeypatch.setattr(h.wiring, "_lineage_cap", cap)
    monkeypatch.setattr(h.launcher, "_save_state", save)
    before = h.wiring.counts["lineage_errors"]
    add_runs(h, [synthetic_run(str(uuid.UUID(int=200 + n)), REPO_A, 10.0 + n, 2000 + n) for n in range(6)])
    assert on_disk(h, REPO_A).archived_count > 0 and full["failed"] >= 1
    assert h.wiring.counts["lineage_errors"] > before
    assert h.wiring._lineage_flags(REPO_A)["history_incomplete"] is False


def test_one_archive_holds_many_entries_and_a_cut_compaction_does_not_jam_the_cap(tmp_path, _temp_home, monkeypatch):
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 1)
    h = LH(tmp_path)
    h.wiring.lineage_cap = 10
    add_runs(h, [synthetic_run(str(uuid.UUID(int=300 + n)), REPO_A, 10.0 + n, 3000 + n) for n in range(14)])
    store = on_disk(h, REPO_A)
    assert store.archived_count >= 4 and all(a["count"] >= 2 for a in store.archives)  # down to 90%: not one per save
    assert len(store.archives) < store.archived_count
    # a compaction cut after its archive file was written, before the live file was replaced: the next one reuses it
    stray = h.wiring._lineage_dir() / f"{REPO_A[2:]}.archive-{len(store.archives) + 1}.jsonl"
    stray.write_bytes(b"left over" + bytes([10]))
    errors = h.wiring.counts["lineage_errors"]
    add_runs(h, [synthetic_run(str(uuid.UUID(int=400 + n)), REPO_A, 50.0 + n, 4000 + n) for n in range(3)])
    after = on_disk(h, REPO_A)
    assert h.wiring.counts["lineage_errors"] == errors and len(after.archives) == len(store.archives) + 1
    lg.fold(stray.read_bytes())  # replaced by a real archive


# --- the read routes ---------------------------------------------------------------------------------------------------
def migrated_h(tmp_path) -> LH:
    h = LH(tmp_path, start=False)
    doc = synthetic_state()
    # canaries: a check name and a path-like export message in the gate reasons; a path in the repo folder
    doc["runs"][0]["runner"]["versions"]["7"]["lines"].append(
        {"gate": "hard_checks", "passed": False, "reason": "It broke the rule 'my private check'",
         "code": "failed_check", "numbers": {"failed": 1}})
    state = {"version": 1, "records": [], "last_versions": {}, "last_repos": None, "requests": [], "wiped": [],
             "loops": doc}
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), json.dumps(state).encode())
    h.launcher.start()
    return h


@pytest.mark.parametrize("privacy", ["off", "semi", "full"])
def test_the_lineage_route_holds_numbers_hashes_and_labels_only(tmp_path, _temp_home, privacy):
    h = migrated_h(tmp_path)
    answer = h.wiring.lineage({"repo": REPO_A, "privacy": privacy})
    text = json.dumps(answer)
    assert not any(c in text for c in CANARIES) and "Plan my week" not in text
    assert answer["active"] == vid(commit(1), tree(1)) and answer["total_entries"] == 9 and answer["truncated"] == 0
    assert {"rules_id": tree(2), "ids": [vid(commit(2), tree(2)), vid(commit(12), tree(2))]} in answer["same_rules"]
    assert answer["readable"] is True and answer["history_incomplete"] is False
    status, served = agents_api.loop_reply(agents_api.CollectorAnswer("ok", answer, 200), "lineage")
    assert status == 200 and served["entries"] == answer["entries"]


@pytest.mark.parametrize("privacy", ["off", "semi", "full"])
def test_the_timeline_route_masks_the_goal_and_holds_no_content(tmp_path, _temp_home, privacy):
    h = migrated_h(tmp_path)
    answer = h.wiring.timeline({"privacy": privacy})
    text = json.dumps(answer)
    assert not any(c in text for c in CANARIES)
    assert ("Plan my week" in text) == (privacy == "off")  # S-3: the goal is free text
    assert ("synthetic" in text) == (privacy != "full")  # the repo's name, as in detail
    assert all(x["name"] == "cal" for x in answer["loops"] if x["name"] is not None)
    a = next(x for x in answer["loops"] if x["repo"] == REPO_A)
    assert a["active"] == vid(commit(1), tree(1)) and a["approvals"][0]["number"] == 6
    assert [s["reason"] for s in a["stops"]] == ["user", "user", "user"]
    assert {x["repo"] for x in answer["loops"]} == {REPO_A, REPO_B} and len(answer["loops"]) >= 2
    assert all(d["usd"] >= 0 and len(d["day"]) == 10 for d in answer["version_spend_by_day"])
    assert {r["repo"] for r in answer["run_spend"]} == {REPO_A, REPO_B} and len(answer["run_spend"]) == 4
    assert all(r["usd"] >= 0 for r in answer["run_spend"])  # the whole run's spend, setup included
    status, _served = agents_api.loop_reply(agents_api.CollectorAnswer("ok", answer, 200), "timeline")
    assert status == 200


@pytest.mark.parametrize("body,status", [
    ({"repo": "h:" + "9" * 16}, 404), ({"repo": "not a repo"}, 400), ({"repo": REPO_A, "privacy": "loud"}, 400),
    ({"repo": REPO_A, "path": "x"}, 400), ({}, 400), ("x", 400)])
def test_the_lineage_route_refuses_unknown_repos_and_bad_bodies(tmp_path, _temp_home, body, status):
    h = migrated_h(tmp_path)
    with pytest.raises(loop_wiring.WiringError) as caught:
        h.wiring.lineage(body)
    assert caught.value.status == status


@pytest.mark.parametrize("body", [{"privacy": "loud"}, {"repo": REPO_A}, "x"])
def test_the_timeline_route_refuses_bad_bodies(tmp_path, _temp_home, body):
    h = migrated_h(tmp_path)
    with pytest.raises(loop_wiring.WiringError) as caught:
        h.wiring.timeline(body)
    assert caught.value.status == 400


def test_an_oversize_lineage_answer_is_cut_with_a_count(tmp_path, _temp_home, monkeypatch):
    h = migrated_h(tmp_path)
    monkeypatch.setattr(loop_wiring, "LINEAGE_ANSWER_BYTES", 6000)
    answer = h.wiring.lineage({"repo": REPO_A, "privacy": "full"})
    assert 0 < len(answer["entries"]) < 9 and answer["truncated"] == 9 - len(answer["entries"])
    assert len(json.dumps(answer)) < 6000 + 4000  # one entry may go over the budget, never more
    monkeypatch.setattr(loop_wiring, "LINEAGE_ANSWER_ENTRIES", 2)
    assert len(h.wiring.lineage({"repo": REPO_A, "privacy": "full"})["entries"]) <= 2


def test_the_server_allow_lists_exactly_the_two_new_read_actions():
    assert agents_api.LOOP_ACTIONS["lineage"] == "lineage" and agents_api.LOOP_ACTIONS["timeline"] == "timeline"
    assert agents_api.loop_request("lineage", {"repo": REPO_A, "privacy": "semi"}) == {"repo": REPO_A, "privacy": "semi"}
    assert agents_api.loop_request("lineage", {"repo": "../etc"}) is None
    assert agents_api.loop_request("lineage", {"repo": REPO_A, "extra": 1}) is None
    assert agents_api.loop_request("timeline", {"privacy": "full"}) == {"privacy": "full"}
    assert agents_api.loop_request("timeline", {"repo": REPO_A}) is None
    from core.agents import collector
    assert collector.LOOP_ROUTES["lineage"] == "lineage" and collector.LOOP_ROUTES["timeline"] == "timeline"



# --- review round: more of each rule ---------------------------------------------------------------------------------
def test_a_line_with_a_good_chain_but_the_wrong_seq_refuses_the_file():
    events = lg.fold(_raw()).events[:2]
    one = lg.line_bytes(1, lg.GENESIS, *events[0])
    two = lg.line_bytes(3, lg.chain_hash(one), *events[1])  # chained on, numbered past a missing line
    lg.fold(one + b"\n" + lg.line_bytes(2, lg.chain_hash(one), *events[1]) + b"\n")
    with pytest.raises(lg.LineageError):
        lg.fold(one + b"\n" + two + b"\n")


def test_an_active_version_a_later_run_starts_from_stays_active():
    store = lg.Store()
    one = Sim(run_id="one")
    one.setup()
    one.candidate(1)
    one.holdout(0.7)
    one.send(lr.Decision("one:card1", True))
    synced(store, meta_for("one", REPO_A, 1.0), one)
    v6 = vid(commit(1), tree(1))
    assert store.entries[v6]["state"] == "approved"
    went_live(store, v6)
    assert store.entries[v6]["state"] == "active"
    two = Sim(run_id="two", start={"number": 6, "commit": commit(1), "tree_hash": tree(1)})  # the same commit: one id
    two.setup(dev=0.6)
    synced(store, meta_for("two", REPO_A, 2.0), two)
    entry = store.entries[v6]
    assert entry["state"] == "active" and len(entry["appearances"]) == 2  # a start ("retired") never lowers it


def test_lv_fields_reads_each_field_from_the_run_and_its_record():
    sim = Sim(run_id="x", repeats=3)
    meta = meta_for("x", REPO_A, 1.0)
    fields = lg.lv_fields(meta, sim.s["run"], "f" * 64)
    run = sim.s["run"]
    assert fields == {"proposer_template": "d" * 64, "driver_sha256": "f" * 64, "sim_format": lg.SIM_FORMAT,
                      "best_of": run["best_of"], "iterations": run["iterations"], "cost_cap_usd": run["cost_cap_usd"],
                      "loop_wall_s": run["loop_wall_s"], "plateau": run["plateau"], "repeats": 3,
                      "writer_model": "sonnet", "eval_model": "haiku", "outer_rules": loop_gates.OUTER_RULES_VERSION}
    assert lg.loop_version_id(fields) != lg.loop_version_id({**fields, "repeats": 1})


def test_a_launch_prepared_before_new_versions_were_numbered_is_refused(tmp_path, _temp_home):
    h = LH(tmp_path)
    prepared = h.wiring.prepare(h.body())
    add_runs(h, [synthetic_run(str(uuid.UUID(int=77)), h.repo_id, 5.0, 77)])  # a version numbered meanwhile
    with pytest.raises(loop_wiring.WiringError) as caught:
        h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                         "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    assert caught.value.status == 409 and not h.wiring.running()
    h.start_loop()  # prepared again: it starts


def test_a_part_written_append_is_cut_back_and_the_next_sync_chains_on(tmp_path, _temp_home, monkeypatch):
    h = LH(tmp_path)
    first = synthetic_run(str(uuid.UUID(int=81)), REPO_A, 1.0, 81)
    add_runs(h, [first])
    path = h.wiring._lineage_path(REPO_A)
    size = path.stat().st_size
    real = loop_wiring.os.fsync
    lineage_fd = {"bad": True}

    def failing(fd):  # only the lineage append's fsync fails, once (the state file's own write goes on)
        if lineage_fd["bad"] and os.path.samestat(os.fstat(fd), os.stat(path)):
            lineage_fd["bad"] = False
            raise OSError("the disk went away")
        return real(fd)
    monkeypatch.setattr(loop_wiring.os, "fsync", failing)
    second = synthetic_run(str(uuid.UUID(int=82)), REPO_A, 2.0, 82)
    add_runs(h, [second])  # the append's data was written, then its fsync failed: cut back to where it was
    assert path.stat().st_size == size and h.wiring.counts["lineage_errors"] == 1
    monkeypatch.undo()
    h.wiring._save(second)  # the next save writes the same lines again, chained on the good file
    store = on_disk(h, REPO_A)
    assert lg.version_id(commit(82), tree(82)) in store.entries


def test_a_failed_migration_leaves_no_history_file_so_the_next_start_migrates_again(tmp_path, _temp_home, monkeypatch):
    h = LH(tmp_path, start=False)
    state = {"loops": synthetic_state()}
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), json.dumps(state).encode())
    real = loop_wiring.LoopWiring._lineage_write_new
    writes = {"n": 0}

    def flaky(self, path, data):
        writes["n"] += 1
        if writes["n"] == 4:  # repo A's two files went; repo B's second fails
            raise OSError("disk full")
        return real(self, path, data)
    monkeypatch.setattr(loop_wiring.LoopWiring, "_lineage_write_new", flaky)
    h.launcher.start()
    folder = h.wiring._lineage_dir()
    assert not any(p.name.endswith((".jsonl", ".migrated.json")) for p in folder.iterdir())
    assert h.wiring.counts["lineage_errors"] == 1 and h.wiring.counts["lineage_migrated"] == 0
    monkeypatch.undo()
    h2 = LH(tmp_path)
    assert h2.wiring.counts["lineage_migrated"] == 2 and len(on_disk(h2, REPO_A).entries) == 9


def test_a_run_saved_before_d1_gets_its_loop_version_id_once_at_load(tmp_path, _temp_home):
    h = migrated_h(tmp_path)
    for run in h.wiring.runs.values():
        assert "loop_version_id" in run.meta  # set once (None here: the canary repo has no git for driver.md)
    store = on_disk(h, REPO_A)
    for run in h.wiring.runs.values():
        if run.meta["repo_id"] == REPO_A:
            got = {a["loop_version_id"] for e in store.entries.values() for a in e["appearances"]
                   if a["run_id"] == run.run_id}
            assert got <= {run.meta["loop_version_id"]}  # the migrated lines and the run's own agree


def test_a_lineage_answer_stays_inside_the_servers_item_budget(tmp_path, _temp_home, monkeypatch):
    h = migrated_h(tmp_path)
    monkeypatch.setattr(loop_wiring, "LINEAGE_ANSWER_NODES", 200)
    answer = h.wiring.lineage({"repo": REPO_A, "privacy": "full"})
    assert 0 < len(answer["entries"]) < 9 and answer["truncated"] == 9 - len(answer["entries"])
    assert sum(loop_wiring._nodes(e) for e in answer["entries"][:-1]) <= 200
    status, _ = agents_api.loop_reply(agents_api.CollectorAnswer("ok", answer, 200), "lineage")
    assert status == 200



def test_a_start_whose_tree_only_the_lineage_knows_keeps_its_number(tmp_path, _temp_home):
    h = LH(tmp_path)
    first = h.start_loop()
    h.drive(first)
    h.decide(first, approve_it=False)
    if not h.run(first).stopped():
        h.wiring.stop({"run_id": first})
    h.drive(first, until=lambda: h.run(first).stopped())
    s0 = h.run(first).runner.s["run"]["start"]["number"]
    with h.wiring._mu:
        h.wiring.versions.pop(h.repo_id, None)  # the versions list no longer names it (as after its cap or a wipe)
    second = h.start_loop()
    assert h.run(second).runner.s["run"]["start"]["number"] == s0  # the lineage still does: v3 stays v3


def test_the_cap_never_archives_a_kept_runs_version(tmp_path, _temp_home):
    h = LH(tmp_path)
    h.wiring.lineage_cap = 3
    add_runs(h, [synthetic_run(str(uuid.UUID(int=500 + n)), REPO_A, 10.0 + n, 5000 + n) for n in range(5)])
    store = on_disk(h, REPO_A)
    assert len(store.entries) == 6 and store.archived_count == 0 and store.archives == []  # every run is still kept
    h2 = LH(tmp_path)  # and a restart's syncs change nothing
    assert set(on_disk(h2, REPO_A).entries) == set(store.entries)



# --- fix round (docs/briefs/s5-2-d1-review.md) ------------------------------------------------------------------------
def test_fr1_a_start_scored_after_its_run_began_reaches_the_lineage():
    store = lg.Store()
    sim = Sim(run_id="s1")
    meta = meta_for("s1", REPO_A, 1.0)
    synced(store, meta, sim)  # the start, before its evals ended: no scores yet
    start = store.entries[vid(START["commit"], START["tree_hash"])]
    assert start["appearances"][0]["scores"]["dev"] is None
    sim.setup(dev=0.55)
    events = synced(store, meta, sim)
    assert [e[0] for e in events] == ["state.changed"] and events[0][2]["state"] == "retired"
    ap = start["appearances"][0]
    assert ap["scores"]["dev"] == pytest.approx(0.55) and ap["scores"]["train"] is not None  # not only the status
    assert synced(store, meta, sim) == []  # and in step after that
    # the live history and a migration of the same record agree
    _doc, stores, _r = migrated({"format": 1, "pins": {}, "versions": {}, "looks": {}, "runs": [saved(meta, sim)]})
    again = stores[REPO_A].entries[start["id"]]["appearances"][0]
    assert again["scores"] == ap["scores"] and again["cost_usd"] == ap["cost_usd"]


def test_fr5_the_last_go_live_line_wins_whatever_the_clock_says():
    store = lg.Store()
    old = Sim(run_id="old")
    old.setup()
    old.candidate(1)
    old.holdout(0.7)
    old.send(lr.Decision("old:card1", True))
    synced(store, meta_for("old", REPO_A, 50.0), old)
    went_live(store, vid(commit(1), tree(1)))
    new = Sim(run_id="new", start={"number": 6, "commit": commit(1), "tree_hash": tree(1)})
    new.setup(dev=0.6)
    new.candidate(2, train=0.7, dev=0.7)
    new.holdout(0.9)
    new.send(lr.Decision("new:card1", True))
    synced(store, meta_for("new", REPO_A, 10.0), new)  # its clock was set back: created "before" the old run
    went_live(store, vid(commit(2), tree(2)))
    assert store.active == vid(commit(2), tree(2))
    assert lg.plan_sync(store, meta_for("old", REPO_A, 50.0), old.runner.record(), NOW) == []  # never taken back
    assert store.entries[vid(commit(1), tree(1))]["state"] == "retired"


def test_fr6_a_candidate_still_in_flight_when_its_run_stops_is_rejected_as_stopped():
    store = lg.Store()
    sim = Sim(run_id="st")
    sim.setup()
    sim.end_proposer(5)
    sim.gates(tree(5))  # a version made; its scoring never ended
    meta = meta_for("st", REPO_A, 1.0)
    synced(store, meta, sim)
    vid5 = next(i for i in store.entries if i.startswith(commit(5)))
    assert store.entries[vid5]["state"] == "candidate"
    sim.send(lr.StopRequested())
    assert sim.s["phase"] == "stopped"
    statuses = {v["status"] for v in sim.s["versions"].values()}
    synced(store, meta, sim)
    entry = store.entries[vid5]
    assert "candidate" in statuses  # the runner leaves it a candidate when the run stops
    assert entry["state"] == "rejected" and entry["decision"] == "stopped"
    assert "stopped" in lg.DECISIONS


def test_fr7_the_cap_archives_never_active_retired_entries_before_revert_targets():
    events = []
    for i, was in enumerate([True, False, True, False]):
        c, t = commit(700 + i), tree(700 + i)
        events += [("entry.created", NOW, {"id": vid(c, t), "commit": c, "tree_hash": t, "rules_id": t,
                                           "made_from": None, "parent_id": None, "source": "run", "state": "retired",
                                           "decision": None, "was_active": was, "edit": None, "first_seen": NOW})]
    store = lg.fold(lg.encode_events(events)[0])
    ids = list(store.entries)
    assert lg.archive_plan(store, (), cap=2) == [ids[1], ids[3]]  # the never-active ones first, oldest first
    assert lg.archive_plan(store, (), cap=1) == [ids[1], ids[3], ids[0]]


def test_fr8_two_approvals_in_one_sync_stay_approved_where_the_migration_made_the_last_active():
    sim = Sim(run_id="two")
    sim.setup()
    sim.candidate(1)
    sim.holdout(0.7)
    sim.send(lr.Decision("two:card1", True))
    sim.candidate(2, train=0.8, dev=0.8)
    sim.holdout(0.9)
    sim.send(lr.Decision("two:card2", True))
    meta = meta_for("two", REPO_A, 1.0)
    live = lg.Store()
    synced(live, meta, sim)  # one sync after both approvals (a missed one between them)
    _doc, stores, _r = migrated({"format": 1, "pins": {}, "versions": {}, "looks": {}, "runs": [saved(meta, sim)]})
    moved = stores[REPO_A]
    # the migration keeps 5.1's meaning (an approval made it active); a 5.2 sync keeps both approved, nothing live
    first, second = vid(commit(1), tree(1)), vid(commit(2), tree(2))
    assert (moved.entries[first]["state"], moved.entries[first]["was_active"]) == ("retired", True)
    assert moved.active == second and moved.entries[second]["state"] == "active"
    assert {live.entries[i]["state"] for i in (first, second)} == {"approved"} and live.active is None
    assert set(live.entries) == set(moved.entries)
    went_live(live, second)
    assert live.active == second and live.entries[first]["state"] == "approved"


def test_fr9_gate_names_codes_and_number_keys_come_from_the_fixed_sets():
    lines = [{"gate": "my_private_check", "passed": False, "reason": "x", "code": "my_private_check",
              "numbers": {"my_private_check": 1, "failed": 2}},
             {"gate": "hard_checks", "passed": False, "reason": "x", "code": "failed_check", "numbers": {"failed": 1}}]
    view = lg._gate_view(lines)
    assert view[0] == {"gate": "other", "passed": False, "code": "other", "numbers": {"failed": 2, "other": 1}}
    assert view[1]["gate"] == "hard_checks" and view[1]["code"] == "failed_check"
    assert "my_private_check" not in json.dumps(view)
    # and the fold refuses a line carrying one, even with a good chain
    events = lg.fold(_raw()).events
    bad = copy.deepcopy(events[:2])
    bad[1][2]["appearance"]["gates"] = [{"gate": "scope", "passed": False, "code": "my_private_check",
                                         "numbers": None}]
    one =lg.canonical({"at": float(bad[0][1]), "data": bad[0][2], "prev": lg.GENESIS, "seq": 1, "type": bad[0][0]})
    two = lg.canonical({"at": float(bad[1][1]), "data": bad[1][2], "prev": lg.chain_hash(one), "seq": 2,
                        "type": bad[1][0]})
    with pytest.raises(lg.LineageError):
        lg.fold(one + b"\n" + two + b"\n")
    assert set(lg.GATE_NAMES) >= set(lr.GATE_NAMES) and set(lg.GATE_CODES) >= set(lr.REASON_LABELS)


def test_fr9_every_number_key_a_gate_gives_is_in_the_fixed_set():
    import ast
    from pathlib import Path
    src = Path(loop_gates.__file__).read_text(encoding="utf-8")
    keys = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.keyword) and node.arg == "numbers" and isinstance(node.value, ast.Dict):
            keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "numbers" for t in node.targets) \
                and isinstance(node.value, ast.Dict):
            keys |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                                                and t.value.id == "numbers" for t in node.targets):
            keys |= {t.slice.value for t in node.targets if isinstance(t, ast.Subscript)
                     and isinstance(t.slice, ast.Constant)}
    assert keys and keys <= lg.GATE_NUMBER_KEYS, keys - lg.GATE_NUMBER_KEYS


def test_fr12_the_fold_refuses_an_entry_created_active_and_an_active_that_was_never_active():
    c, t = commit(800), tree(800)
    entry = {"id": vid(c, t), "commit": c, "tree_hash": t, "rules_id": t, "made_from": None, "parent_id": None,
             "source": "run", "state": "active", "decision": None, "was_active": True, "edit": None, "first_seen": NOW}
    with pytest.raises(lg.LineageError):
        lg.encode_events([("entry.created", NOW, entry)])
    ok = dict(entry, state="approved")
    with pytest.raises(lg.LineageError):
        lg.encode_events([("entry.created", NOW, ok), ("state.changed", NOW, {
            "id": entry["id"], "state": "active", "decision": None, "was_active": False, "run_id": None,
            "number": None, "appearance": None, "active_created": None})])
    lg.fold(lg.encode_events([("entry.created", NOW, ok), ("state.changed", NOW, {
        "id": entry["id"], "state": "active", "decision": None, "was_active": True, "run_id": "r1",
        "number": None, "appearance": None, "active_created": None})])[0])


def test_fr4_a_torn_tail_is_split_off_and_an_earlier_break_still_refuses():
    raw = _raw()
    assert lg.split_torn(raw) == (raw, False)
    assert lg.split_torn(raw + b'{"at":1.0,"da') == (raw, True)  # a cut append
    assert lg.split_torn(raw + b"\x00" * 300) == (raw, True)  # a zero-filled tail
    assert lg.split_torn(b'{"half') == (b"", True)
    lines = raw.split(b"\n")
    broken = b"\n".join(lines[:2] + [lines[2][:-3]] + lines[3:])
    body, torn = lg.split_torn(broken)
    assert not torn
    with pytest.raises(lg.LineageError):
        lg.fold(body)


def test_fr4_the_wiring_keeps_the_torn_bytes_and_says_history_incomplete(tmp_path, _temp_home):
    h = LH(tmp_path)
    add_runs(h, [synthetic_run(str(uuid.UUID(int=901)), REPO_A, 1.0, 901)])
    path = h.wiring._lineage_path(REPO_A)
    good = path.read_bytes()
    path.write_bytes(good + b'{"at":5.0,"data":{"id"')  # a power loss in the middle of an append
    h2 = LH(tmp_path)
    answer = h2.wiring.lineage({"repo": REPO_A, "privacy": "full"})
    assert answer["readable"] is True and answer["history_incomplete"] is True
    assert path.read_bytes() == good  # the whole lines, rewritten atomically
    assert h2.wiring._lineage_path(REPO_A, loop_wiring.TORN_SUFFIX).read_bytes() == good + b'{"at":5.0,"data":{"id"'
    add_runs(h2, [synthetic_run(str(uuid.UUID(int=902)), REPO_A, 2.0, 902)])  # and writing goes on
    assert lg.version_id(commit(902), tree(902)) in on_disk(h2, REPO_A).entries
    h3 = LH(tmp_path)  # the flag is kept across a restart (the .incomplete marker)
    assert h3.wiring.lineage({"repo": REPO_A})["history_incomplete"] is True


def test_a_second_torn_file_never_replaces_the_first_ones_saved_copy(tmp_path, _temp_home, monkeypatch):
    """5.2 FX1 (D9 E-L5): a power loss cuts the file twice over weeks. Each cut's bytes as found are kept in a copy of
    its own (<id>.torn, then <id>.2.torn, ...); the first is never replaced. Past MAX_TORN_COPIES the earliest are kept."""
    monkeypatch.setattr(loop_wiring, "MAX_TORN_COPIES", 2)
    h = LH(tmp_path)
    add_runs(h, [synthetic_run(str(uuid.UUID(int=911)), REPO_A, 1.0, 911)])
    path = h.wiring._lineage_path(REPO_A)
    cuts = []
    for n in range(3):
        good = path.read_bytes()
        cuts.append(good + b'{"at":5.0,"data":{"id' + str(n).encode())
        path.write_bytes(cuts[-1])
        h = LH(tmp_path)
        assert h.wiring.lineage({"repo": REPO_A})["history_incomplete"] is True and path.read_bytes() == good
    first = h.wiring._lineage_path(REPO_A, loop_wiring.TORN_SUFFIX)
    second = h.wiring._lineage_path(REPO_A, ".2" + loop_wiring.TORN_SUFFIX)
    assert first.read_bytes() == cuts[0] and second.read_bytes() == cuts[1]  # the third: no room, nothing replaced
    assert not h.wiring._lineage_path(REPO_A, ".3" + loop_wiring.TORN_SUFFIX).exists()


# --- 5.2 FX1 (D9 E-M2, E-L4): archived runs keep their numbers; a version keeps the appearance that names its run -------
def _fx_entry(eid: str, apps: list) -> dict:
    return {"id": eid, "appearances": [{"run_id": r, "proposed_at": t, "number": n} for r, t, n in apps]}


def test_compact_records_the_archived_runs_starts_and_a_later_compact_keeps_the_earliest():
    s = lg.Store()
    s.entries = {"a": _fx_entry("a", [("r1", 10.0, 2), ("r1", 12.0, 3)]), "b": _fx_entry("b", [("r2", 20.0, 4)]),
                 "u": _fx_entry("u", [("r3", lg.NOT_RECORDED, 5)])}
    assert lg.run_starts({}, s.entries.values()) == {"runs": {"r1": 10.0, "r2": 20.0, "r3": None}, "folded": 0,
                                                     "until": None}
    later = lg.run_starts({"runs": {"r1": 11.0, "r3": None}, "folded": 0, "until": None},
                          [_fx_entry("c", [("r1", 9.0, 6), ("r3", 30.0, 7)])])
    assert later["runs"] == {"r1": 9.0, "r3": 30.0}  # the earliest wins; a time found later fills an untimed run
    assert lg.run_starts({}, [_fx_entry("x", [(lg.NOT_RECORDED, 1.0, 1)])]) == {}  # no run id: nothing kept


def test_past_the_cap_the_oldest_timed_runs_fold_into_a_count(monkeypatch):
    monkeypatch.setattr(lg, "MAX_ARCHIVED_RUNS", 2)
    got = lg.run_starts({}, [_fx_entry("a", [("r1", 1.0, 1), ("r2", 2.0, 2), ("r3", 3.0, 3), ("r4", None, 4)])])
    assert got == {"runs": {"r3": 3.0, "r4": None}, "folded": 2, "until": 2.0}
    assert lg._run_starts_ok(got) and lg._run_starts_ok({})
    for bad in ({"runs": {}, "folded": 1, "until": None}, {"runs": {"r1": "soon"}, "folded": 0, "until": None},
                {"runs": {}, "folded": 0}, {"runs": {"r1": float("nan")}, "folded": 0, "until": None}):
        assert not lg._run_starts_ok(bad), bad


def test_the_run_starts_at_the_cap_with_the_longest_ids_fit_a_third_of_a_header_line():
    """FX1 review 8: the cap is a count; at it, with every run id as long as allowed, the block stays small enough that
    the header (one line, with its archives list and shadow fields) is never refused for it."""
    ids = [f"r{n:03d}" + "x" * 76 for n in range(lg.MAX_ARCHIVED_RUNS + 50)]
    assert all(lg._run_id(r) and len(r) == 80 for r in ids)
    got = lg.run_starts({}, [_fx_entry("a", [(r, 1_700_000_000.123456 + n, n + 1) for n, r in enumerate(ids)])])
    assert len(got["runs"]) == lg.MAX_ARCHIVED_RUNS and got["folded"] == 50 and lg._run_starts_ok(got)
    assert len(json.dumps(got).encode()) < lg.MAX_LINE_BYTES // 3


def test_archiving_a_whole_run_never_shifts_a_later_runs_number():
    old = _fx_entry("old", [("r1", 10.0, 2)])
    newer = [_fx_entry("n2", [("r2", 20.0, 3)]), _fx_entry("n3", [("r3", 30.0, 4)])]
    before = loop_wiring.timed_run_ordinals([old, *newer])
    assert before == {"r1": 1, "r2": 2, "r3": 3}
    archived = lg.run_starts({}, [old])  # r1's only entry left the live file
    assert loop_wiring.timed_run_ordinals(newer, archived) == {"r2": 2, "r3": 3}
    assert loop_wiring.timed_run_ordinals(newer) == {"r2": 1, "r3": 2}  # (what the page showed before FX1)
    folded = {"runs": {}, "folded": 5, "until": 15.0}  # five older runs folded into the count
    assert loop_wiring.timed_run_ordinals(newer, folded) == {"r2": 6, "r3": 7}
    options = loop_wiring.ab_options([e | _view_fields() for e in newer], {"n2": 3, "n3": 4}, "max", archived)
    assert sorted(o["run"] for o in options) == [2, 3]


def test_a_compaction_writes_the_archived_runs_starts_into_the_header_and_a_bad_block_is_refused():
    store = _capped_store(["rejected", "rejected", "retired", "candidate"])
    ids = list(store.entries)
    kept = lg.fold(lg.compact(store, ids[:2], "a" * 16 + ".archive-1.jsonl", NOW)[1])
    assert kept.archived_run_starts == {"runs": {"r": NOW + 0}, "folded": 0, "until": None}  # its earliest time
    header = {"archives": [{"file": "a" * 16 + ".archive-1.jsonl", "count": 1}], "archived_count": 1, "max_number": 3}
    assert lg.fold(lg.encode_events([("archived", NOW, {**header, "run_starts": {
        "runs": {"r": 1.0}, "folded": 0, "until": None}})])[0]).archived_run_starts["runs"] == {"r": 1.0}
    for bad in ({"runs": {}, "folded": 1, "until": None}, {"runs": {"not a run id!": 1.0}, "folded": 0, "until": None}):
        with pytest.raises(lg.LineageError):
            lg.fold(lg.encode_events([("archived", NOW, {**header, "run_starts": bad})])[0])


def test_a_store_folds_the_archive_headers_run_starts():
    s = lg.Store()
    s.entries = {}
    data = {"archives": [{"file": "a" * 64 + ".archive-1.jsonl", "count": 1}], "archived_count": 1, "max_number": 3,
            "run_starts": {"runs": {"r1": 10.0}, "folded": 0, "until": None}}
    lg._apply(s, "archived", 1.0, data)
    assert s.archived_run_starts == data["run_starts"]


def test_a_version_seen_in_more_than_100_runs_keeps_the_appearance_that_names_its_run():
    apps = [(f"r{i:03d}", float(i), 2 if i == 0 else 9) for i in range(150)]  # first named 2 in r000, then repeated
    view = lg.entry_view(_fx_entry("v", apps) | _view_fields())
    assert len(view["appearances"]) == lg.VIEW_APPEARANCES and view["appearances_total"] == 150
    assert view["appearances"][0]["run_id"] == "r000" and view["appearances"][0]["number"] == 2 == view["number"]
    assert [a["run_id"] for a in view["appearances"][1:]] == [f"r{i:03d}" for i in range(51, 150)]
    recent = [(f"r{i:03d}", float(i), 2 if i == 120 else 9 if i < 120 else 2) for i in range(150)]
    plain = lg.entry_view(_fx_entry("w", recent) | _view_fields())  # its first number is among the newest 100: as before
    assert [a["run_id"] for a in plain["appearances"]] == [f"r{i:03d}" for i in range(50, 150)]
    short = lg.entry_view(_fx_entry("s", apps[:30]) | _view_fields())
    assert len(short["appearances"]) == 30


def _view_fields() -> dict:
    return {"commit": "c" * 40, "tree_hash": None, "rules_id": None, "made_from": None, "parent_id": None,
            "state": "retired", "decision": None, "was_active": False, "edit": None, "first_seen": None,
            "source": "run"}


def test_fr2_a_file_behind_its_head_is_flagged_and_numbers_stay_unique(tmp_path, _temp_home):
    h = LH(tmp_path)
    add_runs(h, [synthetic_run(str(uuid.UUID(int=910 + n)), REPO_A, 1.0 + n, 910 + n) for n in range(3)])
    head = h.wiring._lineage_heads[REPO_A]
    store = on_disk(h, REPO_A)
    assert head == {"seq": store.seq, "last_hash": store.last_hash, "max_number": store.max_number()}
    h.wiring._save(None)  # the head goes into the state file
    assert state_doc(h)["loops"]["lineage_heads"][REPO_A] == head
    path = h.wiring._lineage_path(REPO_A)
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join(lines[:-3]) + b"\n")  # cut at a line boundary (it folds cleanly)
    h2 = LH(tmp_path)
    assert h2.wiring.lineage({"repo": REPO_A})["history_incomplete"] is True
    assert h2.wiring._number_floor(REPO_A) == head["max_number"] + 1  # never below what was written
    path.write_bytes(b"not a lineage file\n")  # unreadable: numbering still goes on past the head
    h3 = LH(tmp_path)
    assert h3.wiring._number_floor(REPO_A) == head["max_number"] + 1


def test_fr3_a_migration_killed_part_way_is_done_again_from_the_start(tmp_path, _temp_home):
    h = LH(tmp_path, start=False)
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), json.dumps({"loops": synthetic_state()}).encode())
    folder = h.wiring._lineage_dir()
    folder.mkdir(parents=True)
    (folder / f"{REPO_A[2:]}.jsonl").write_bytes(b"half a migration\n")  # what a kill left (no marker)
    (folder / f"{REPO_B[2:]}.migrated.json").write_bytes(b"{}")
    h.launcher.start()
    assert (folder / loop_wiring.MIGRATED_MARKER).is_file() and h.wiring.counts["lineage_migrated"] == 2
    assert len(on_disk(h, REPO_A).entries) == 9 and h.wiring.counts["lineage_refused"] == 0


def test_fr3_no_line_is_written_anywhere_until_the_marker_exists(tmp_path, _temp_home, monkeypatch):
    h = LH(tmp_path, start=False)
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), json.dumps({"loops": synthetic_state()}).encode())

    def boom(*_a, **_k):
        raise ValueError("cut")
    monkeypatch.setattr(lg, "migrate", boom)
    h.launcher.start()
    assert h.wiring._lineage_ready is False
    add_runs(h, [synthetic_run(str(uuid.UUID(int=920)), h.repo_id, 1.0, 920)])  # a new repo, while held
    folder = h.wiring._lineage_dir()
    assert not [p.name for p in folder.iterdir()]  # nothing: no .jsonl that would stop the next migration
    assert h.wiring.lineage({"repo": h.repo_id})["history_incomplete"] is True
    monkeypatch.undo()
    h2 = LH(tmp_path)
    assert (folder / loop_wiring.MIGRATED_MARKER).is_file() and h2.wiring.counts["lineage_migrated"] == 3


@pytest.mark.parametrize("fault", ["scandir", "remove"])
def test_fr3_a_folder_that_cannot_be_listed_or_a_file_that_will_not_go_stops_the_migration(
        tmp_path, _temp_home, monkeypatch, fault):
    h = LH(tmp_path, start=False)
    h.launcher.ensure_folder()
    launcher.agents_settings._write(h.launcher._state_path(), json.dumps({"loops": synthetic_state()}).encode())
    folder = h.wiring._lineage_dir()
    folder.mkdir(parents=True)
    (folder / f"{REPO_A[2:]}.jsonl").write_bytes(b"left over\n")

    real = getattr(loop_wiring.os, fault)

    def refuse(path, *a, **k):  # only inside the lineage folder
        if str(folder) in str(path):
            raise OSError("no")
        return real(path, *a, **k)
    monkeypatch.setattr(loop_wiring.os, fault, refuse)
    h.launcher.start()
    monkeypatch.undo()
    assert h.wiring._lineage_ready is False and not (folder / loop_wiring.MIGRATED_MARKER).exists()
    assert (folder / f"{REPO_A[2:]}.jsonl").read_bytes() == b"left over\n"
    h2 = LH(tmp_path)
    assert (folder / loop_wiring.MIGRATED_MARKER).is_file() and len(on_disk(h2, REPO_A).entries) == 9


def test_fr10_a_failed_compaction_never_says_history_incomplete(tmp_path, _temp_home, monkeypatch):
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 1)
    h = LH(tmp_path)
    h.wiring.lineage_cap = 2

    def refuse(*_a, **_k):
        raise lg.LineageError("no")
    monkeypatch.setattr(lg, "compact", refuse)
    add_runs(h, [synthetic_run(str(uuid.UUID(int=930 + n)), REPO_A, 1.0 + n, 930 + n) for n in range(4)])
    assert h.wiring.counts["lineage_errors"] > 0
    assert h.wiring.lineage({"repo": REPO_A})["history_incomplete"] is False
    assert not h.wiring._lineage_path(REPO_A, loop_wiring.INCOMPLETE_SUFFIX).exists()


def test_fr11_each_timeline_version_carries_its_cost(tmp_path, _temp_home):
    h = migrated_h(tmp_path)
    a = next(x for x in h.wiring.timeline({"privacy": "full"})["loops"] if x["repo"] == REPO_A)
    assert all("cost_usd" in v for v in a["versions"])
    assert any(v["cost_usd"] for v in a["versions"]) and any(v["cost_usd"] is None for v in a["versions"])


def test_fr13_the_deepest_lineage_answer_path_sits_at_the_servers_depth_limit(tmp_path, _temp_home):
    h = migrated_h(tmp_path)
    answer = h.wiring.lineage({"repo": REPO_A, "privacy": "full"})

    def depth(v, d=0):
        if isinstance(v, dict):
            return max([d, *(depth(x, d + 1) for x in v.values())])
        if isinstance(v, list):
            return max([d, *(depth(x, d + 1) for x in v)])
        return d
    # answer -> entries -> [i] -> appearances -> [j] -> gates -> [k] -> numbers -> a number
    assert any(g["numbers"] for e in answer["entries"] for a in e["appearances"] if isinstance(a["gates"], list)
               for g in a["gates"])
    assert depth(answer) == agents_api.LOOP_MAX_DEPTH == 8
    assert agents_api.loop_reply(agents_api.CollectorAnswer("ok", answer, 200), "lineage")[0] == 200


pytestmark = pytest.mark.timeout(240)  # the wiring tests run real git and eval children
