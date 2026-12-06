"""core.layouts: the document's validation and the JSON file store. Every file lives under tmp_path."""

import copy
import json
import logging
import os
import threading

import pytest
from pydantic import ValidationError

from core import layouts as lo

SECRET = "SE" "CRET-VALUE-9931"


def item(n=1, **over):
    return {"id": f"system-{n}", "widget": "system", "x": 0, "y": 0, "w": 6, "h": 4, **over}


def layout(lid="mine", items=None, **over):
    return {"id": lid, "name": "Mine", "hint": "my layout", "items": [item()] if items is None else items, **over}


def document(layouts=None, active="mine"):
    return {"version": 2, "active": active, "layouts": [layout()] if layouts is None else layouts}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "dashboard-layouts.json"


def stray_files(folder):
    return sorted(p.name for p in folder.iterdir() if p.name != "dashboard-layouts.json")


def bad(value):
    with pytest.raises(ValidationError):
        lo.validate(value)


# --- the empty document, and a round trip -----------------------------------------------------------------------------

def test_the_empty_document():
    assert lo.empty() == {"version": 2, "active": None, "layouts": []}
    first = lo.empty()
    first["layouts"].append(1)
    assert lo.empty()["layouts"] == []  # a fresh copy


def test_a_valid_document_round_trips_unchanged():
    doc = document([layout(lid="focus", builtin="focus", items=[item(1, settings={"symbols": ["AAPL"], "n": None}), item(2, x=6, w=6)])], active="focus")
    assert lo.validate(doc) == doc


def test_absent_optional_keys_stay_absent_and_the_hint_defaults_to_empty():
    cleaned = lo.validate({"version": 2, "active": None, "layouts": [{"id": "a", "name": "A", "items": [item()]}]})
    assert cleaned["layouts"][0] == {"id": "a", "name": "A", "hint": "", "items": [item()]}
    assert "builtin" not in cleaned["layouts"][0] and "settings" not in cleaned["layouts"][0]["items"][0]


def test_an_explicit_null_builtin_or_settings_is_dropped():
    cleaned = lo.validate(document([layout(builtin=None, items=[item(settings=None)])]))
    assert "builtin" not in cleaned["layouts"][0] and "settings" not in cleaned["layouts"][0]["items"][0]


def test_an_unknown_widget_id_is_allowed():
    assert lo.validate(document([layout(items=[item(widget="from-the-future")])]))


def test_overlapping_items_are_not_this_modules_business():
    assert lo.validate(document([layout(items=[item(1), item(2)])]))  # same spot: the frontend checks overlap


def test_no_active_layout_is_allowed_and_active_need_not_exist():
    assert lo.validate(document(active=None))["active"] is None
    assert lo.validate(document(active="overview"))["active"] == "overview"  # a preset that has no saved copy


# --- every validation edge ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("over", [{"x": 11, "w": 1}, {"y": 500}, {"w": 12}, {"h": 24}, {"x": 6, "w": 6}])
def test_the_largest_values_are_allowed(over):
    assert lo.validate(document([layout(items=[item(**over)])]))


@pytest.mark.parametrize("over", [
    {"x": -1}, {"y": -1}, {"w": 0}, {"h": 0}, {"w": 13}, {"h": 25}, {"y": 501}, {"x": 12, "w": 1}, {"x": 7, "w": 6}, {"x": 11, "w": 2},
    {"x": 1.5}, {"x": 1.0}, {"x": True}, {"w": 2.0}, {"h": "4"}, {"h": True}, {"y": True}, {"y": 1.0}, {"w": None}, {"x": 0, "w": 12, "h": 4.5},
])
def test_out_of_range_and_non_integer_geometry_is_refused(over):
    bad(document([layout(items=[item(**over)])]))


@pytest.mark.parametrize("lid", ["", "A", "has space", "under_score", "x" * 41, "é", "a/b", "a\n"])
def test_layout_ids_must_match_the_pattern(lid):
    bad(document([layout(lid=lid)], active=None))


@pytest.mark.parametrize("lid", ["a", "my-layout-2", "x" * 40, "0"])
def test_good_layout_ids(lid):
    assert lo.validate(document([layout(lid=lid)], active=lid))


@pytest.mark.parametrize("widget", ["", "System", "a b", "x" * 41, "a.b", "é", "a\n"])
def test_widget_ids_must_match_the_pattern(widget):
    bad(document([layout(items=[item(widget=widget)])]))


@pytest.mark.parametrize("widget", ["a", "my_widget-2", "x" * 40])
def test_good_widget_ids(widget):
    assert lo.validate(document([layout(items=[item(widget=widget)])]))


@pytest.mark.parametrize("iid", ["", "Up", "a b", "x" * 49, "a.b"])
def test_item_ids_must_match_the_pattern(iid):
    bad(document([layout(items=[item(id=iid)])]))


def test_an_item_id_of_48_characters_is_allowed():
    assert lo.validate(document([layout(items=[item(id="x" * 48)])]))


@pytest.mark.parametrize("name, ok", [("", False), ("A", True), ("n" * 60, True), ("n" * 61, False), (5, False), (None, False)])
def test_names_are_1_to_60_characters(name, ok):
    if ok:
        assert lo.validate(document([layout(name=name)]))
    else:
        bad(document([layout(name=name)]))


@pytest.mark.parametrize("hint, ok", [("", True), ("h" * 120, True), ("h" * 121, False), (3, False)])
def test_hints_are_up_to_120_characters(hint, ok):
    if ok:
        assert lo.validate(document([layout(hint=hint)]))
    else:
        bad(document([layout(hint=hint)]))


@pytest.mark.parametrize("builtin", ["overview", "focus", "markets"])
def test_the_three_preset_ids_are_valid_builtins(builtin):
    assert lo.validate(document([layout(lid=builtin, builtin=builtin)], active=builtin))["layouts"][0]["builtin"] == builtin


@pytest.mark.parametrize("builtin", ["", "Overview", "other", "mine", 1, True])
def test_any_other_builtin_is_refused(builtin):
    bad(document([layout(builtin=builtin)]))


def test_at_most_30_layouts():
    many = [layout(lid=f"l{n}", items=[]) for n in range(30)]
    assert len(lo.validate(document(many, active=None))["layouts"]) == 30
    bad(document(many + [layout(lid="l30", items=[])], active=None))


def test_at_most_40_items_per_layout():
    forty = [item(n, x=(n % 12), w=1, y=n // 12) for n in range(40)]
    assert len(lo.validate(document([layout(items=forty)]))["layouts"][0]["items"]) == 40
    bad(document([layout(items=forty + [item(40)])]))


def test_an_empty_layout_is_allowed():
    assert lo.validate(document([layout(items=[])]))


def test_duplicate_layout_ids_are_refused():
    bad(document([layout("a"), layout("a")], active=None))


def test_duplicate_item_ids_within_a_layout_are_refused_but_the_same_id_in_two_layouts_is_fine():
    bad(document([layout(items=[item(1), item(1, x=6)])]))
    assert lo.validate(document([layout("a"), layout("b")], active=None))


@pytest.mark.parametrize("value", [
    None, [], "x", 3, {}, {"version": 2}, {"version": 2, "layouts": []},  # active is required (null is the "none" value)
    {"version": 1, "active": None, "layouts": []}, {"version": 3, "active": None, "layouts": []},
    {"version": True, "active": None, "layouts": []}, {"version": "2", "active": None, "layouts": []},
    {"version": 2, "active": None, "layouts": {}}, {"version": 2, "active": 5, "layouts": []},
    {"version": 2, "active": "A", "layouts": []}, {"version": 2, "active": None, "layouts": [], "extra": 1},
])
def test_a_wrong_document_shape_is_refused(value):
    bad(value)


@pytest.mark.parametrize("where", ["document", "layout", "item"])
def test_unknown_keys_are_refused_at_every_level(where):
    doc = document()
    target = {"document": doc, "layout": doc["layouts"][0], "item": doc["layouts"][0]["items"][0]}[where]
    target["extra"] = 1
    bad(doc)


def test_settings_must_be_an_object_and_may_hold_anything():
    assert lo.validate(document([layout(items=[item(settings={"a": [1, {"b": None}], "c": "é"})])]))
    assert lo.validate(document([layout(items=[item(settings={})])]))["layouts"][0]["items"][0]["settings"] == {}
    for not_an_object in ([1], "s", 3, True):
        bad(document([layout(items=[item(settings=not_an_object)])]))


def _nested(depth):
    value = "leaf"
    for _ in range(depth):
        value = {"k": value}
    return value


def test_settings_may_nest_16_levels_and_not_17():
    assert lo.validate(document([layout(items=[item(settings=_nested(lo.MAX_SETTINGS_DEPTH))])]))
    bad(document([layout(items=[item(settings=_nested(lo.MAX_SETTINGS_DEPTH + 1))])]))
    def lists(count):
        chain = []
        for _ in range(count):
            chain = [chain]
        return chain

    # lists count too: the settings object is level 1 and lists(n) is n + 1 nested lists (the innermost is empty)
    assert lo.validate(document([layout(items=[item(settings={"a": lists(lo.MAX_SETTINGS_DEPTH - 2)})])]))  # level 16
    bad(document([layout(items=[item(settings={"a": lists(lo.MAX_SETTINGS_DEPTH - 1)})])]))  # level 17


def test_very_deep_settings_are_refused_without_recursing():
    deep = []
    for _ in range(100_000):
        deep = [deep]
    bad(document([layout(items=[item(settings={"a": deep})])]))


def test_the_limits_are_the_documented_numbers():
    assert (lo.MAX_BYTES, lo.MAX_SETTINGS_DEPTH, lo.MAX_LAYOUTS, lo.MAX_ITEMS, lo.MAX_ROWS, lo.MAX_Y, lo.COLUMNS) == (
        262144, 16, 30, 40, 24, 500, 12)


def test_settings_16_levels_deep_pass_and_17_do_not_by_the_literal_numbers():
    sixteen = {}
    for _ in range(15):
        sixteen = {"k": sixteen}
    assert lo.validate(document([layout(items=[item(settings=sixteen)])]))
    bad(document([layout(items=[item(settings={"k": sixteen})])]))


def _padded(size, pad_char="x"):
    return document([layout(items=[item(settings={"pad": pad_char * size})])])


def test_the_whole_document_is_at_most_256_kb():
    base = len(json.dumps(_padded(0), ensure_ascii=False, separators=(",", ":")).encode())
    assert lo.validate(_padded(lo.MAX_BYTES - base))  # exactly at the limit
    with pytest.raises(lo.LayoutsTooLarge):
        lo.validate(_padded(lo.MAX_BYTES - base + 1))


def test_the_size_counts_bytes_not_characters():
    base = len(json.dumps(_padded(0), ensure_ascii=False, separators=(",", ":")).encode())
    chars = (lo.MAX_BYTES - base) // 2 + 1  # an accented letter is 2 bytes: over the limit in bytes, under it in characters
    assert chars < lo.MAX_BYTES - base
    with pytest.raises(lo.LayoutsTooLarge):
        lo.validate(_padded(chars, "é"))


def test_validation_does_not_change_its_input():
    doc = document([layout(lid="focus", builtin="focus", items=[item(settings={"a": 1})])], active="focus")
    before = copy.deepcopy(doc)
    lo.validate(doc)
    assert doc == before


def test_error_field_names_a_field_never_a_value():
    with pytest.raises(ValidationError) as raised:
        lo.validate(document([layout(items=[item(w=99)])]))
    assert lo.error_field(raised.value) == "layouts.items.w"
    with pytest.raises(ValidationError) as raised:
        lo.validate(document([layout(name=SECRET * 10)]))
    assert lo.error_field(raised.value) == "layouts.name"
    with pytest.raises(ValidationError) as raised:
        lo.validate(5)
    assert lo.error_field(raised.value) == "body"


# --- the store ---------------------------------------------------------------------------------------------------------

def test_a_missing_file_is_the_empty_document_and_is_not_created(path):
    store = lo.LayoutStore(path)
    assert store.get() == lo.empty() and not path.exists()


def test_a_memory_only_store_round_trips_and_writes_nothing(tmp_path):
    store = lo.LayoutStore(None)
    assert store.set(document()) == document() and store.get() == document()
    assert list(tmp_path.iterdir()) == []


def test_set_writes_the_file_and_a_new_store_loads_it(path):
    saved = lo.LayoutStore(path).set(document([layout(items=[item(settings={"name": "Café"})])]))
    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == saved and "Café" in text  # not escaped
    assert lo.LayoutStore(path).get() == saved


def test_get_returns_a_copy(path):
    store = lo.LayoutStore(path)
    store.set(document())
    got = store.get()
    got["layouts"].clear()
    assert store.get() == document()


def test_set_returns_a_copy(path):
    store = lo.LayoutStore(path)
    returned = store.set(document())
    returned["layouts"].clear()
    assert store.get() == document()


def test_set_replaces_the_whole_document(path):
    store = lo.LayoutStore(path)
    store.set(document([layout("a"), layout("b")], active="a"))
    store.set(document([layout("c")], active="c"))
    assert [entry["id"] for entry in store.get()["layouts"]] == ["c"] and store.get()["active"] == "c"


@pytest.mark.parametrize("content", [
    b"", b"not json", b"[]", b'{"version": 1, "widgets": {}}', b"\xff\xfe\x00bad", b'{"version": 2}',
    json.dumps(document([layout(items=[item(w=99)])])).encode(), b"[" * 5000 + b"]" * 5000,
])
def test_an_unusable_file_is_the_empty_document_and_is_left_alone(path, content, caplog):
    path.write_bytes(content)
    with caplog.at_level(logging.INFO):
        store = lo.LayoutStore(path)
    assert store.get() == lo.empty() and path.read_bytes() == content
    assert caplog.records and "empty document" in caplog.text


def test_a_file_over_the_size_limit_is_the_empty_document(path):
    path.write_text(json.dumps(_padded(lo.MAX_BYTES)), encoding="utf-8")
    assert lo.LayoutStore(path).get() == lo.empty()


def test_nothing_private_is_logged_for_a_bad_file(path, caplog):
    bad_doc = document([layout(name=SECRET, items=[item(w=99, settings={"s": SECRET})])])
    path.write_text(json.dumps(bad_doc), encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        lo.LayoutStore(path)
    assert caplog.records and SECRET not in caplog.text and str(path) not in caplog.text


def test_an_unreadable_file_is_the_empty_document(path, monkeypatch, caplog):
    path.write_text("{}", encoding="utf-8")
    real = type(path).read_text

    def broken(self, *args, **kwargs):
        if self == path:
            raise PermissionError(f"denied: {path}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", broken)
    with caplog.at_level(logging.DEBUG):
        store = lo.LayoutStore(path)
    assert store.get() == lo.empty() and str(path) not in caplog.text and "could not be read" in caplog.text


def test_an_invalid_file_is_replaced_by_the_next_save(path):
    path.write_text("garbage", encoding="utf-8")
    store = lo.LayoutStore(path)
    store.set(document())
    assert json.loads(path.read_text(encoding="utf-8")) == document()


# --- atomic write, retry, lock -----------------------------------------------------------------------------------------

def test_the_file_is_written_through_a_temp_file_in_the_same_folder_then_replaced(path, monkeypatch):
    real = os.replace
    seen = []

    def spy(source, target):
        seen.append((os.path.dirname(source), os.path.basename(str(target)), os.path.exists(source)))
        return real(source, target)

    monkeypatch.setattr(os, "replace", spy)
    lo.LayoutStore(path).set(document())
    assert seen == [(str(path.parent), path.name, True)]


def test_the_temp_file_is_fsynced_before_the_replace(path, monkeypatch):
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    lo.LayoutStore(path).set(document())
    assert order == ["fsync", "replace"]


def test_a_failed_write_changes_nothing_and_leaves_no_temp_file(path, tmp_path, monkeypatch, caplog):
    store = lo.LayoutStore(path)
    store.set(document())
    before = path.read_bytes()

    def broken(source, target):
        raise OSError(f"cannot write {SECRET}")

    monkeypatch.setattr(os, "replace", broken)
    with caplog.at_level(logging.DEBUG), pytest.raises(lo.LayoutsUnwritable) as raised:
        store.set(document([layout("other")], active="other"))
    assert str(raised.value) == "OSError" and SECRET not in caplog.text
    assert path.read_bytes() == before and store.get() == document()  # neither the file nor the memory changed
    assert stray_files(tmp_path) == []


def test_a_missing_folder_is_unwritable_not_a_crash(tmp_path):
    store = lo.LayoutStore(tmp_path / "no-such-folder" / "dashboard-layouts.json")
    with pytest.raises(lo.LayoutsUnwritable):
        store.set(document())
    assert store.get() == lo.empty()


def test_a_sharing_violation_is_retried_then_succeeds(path, monkeypatch):
    real = os.replace
    calls = []

    def flaky(source, target):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("busy")
        return real(source, target)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(lo, "RETRY_DELAY_S", 0)
    lo.LayoutStore(path).set(document())
    assert len(calls) == 3 and json.loads(path.read_text(encoding="utf-8")) == document()


def test_a_permanent_sharing_violation_gives_up_after_the_attempts(path, tmp_path, monkeypatch):
    calls = []

    def busy(source, target):
        calls.append(1)
        raise PermissionError("busy")

    monkeypatch.setattr(os, "replace", busy)
    monkeypatch.setattr(lo, "RETRY_DELAY_S", 0)
    with pytest.raises(lo.LayoutsUnwritable):
        lo.LayoutStore(path).set(document())
    assert len(calls) == lo.RETRY_ATTEMPTS and stray_files(tmp_path) == [] and not path.exists()


def test_the_retry_waits_between_attempts(path, monkeypatch):
    waits = []
    real = os.replace
    calls = []

    def flaky(source, target):
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError("busy")
        return real(source, target)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(lo.time, "sleep", waits.append)
    lo.LayoutStore(path).set(document())
    assert waits == [lo.RETRY_DELAY_S]


def test_an_invalid_value_never_reaches_the_file_or_memory(path):
    store = lo.LayoutStore(path)
    with pytest.raises(ValidationError):
        store.set(document([layout(items=[item(w=99)])]))
    with pytest.raises(lo.LayoutsTooLarge):
        store.set(_padded(lo.MAX_BYTES))
    assert not path.exists() and store.get() == lo.empty()


def test_concurrent_saves_never_corrupt_the_file(path):
    store = lo.LayoutStore(path)
    errors = []

    def worker(n):
        try:
            for k in range(15):
                store.set(document([layout(f"w{n}-{k}", items=[])], active=None))
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == store.get() and lo.LayoutStore(path).get() == on_disk  # the file holds exactly what memory holds


def test_the_lock_is_held_during_the_write(path, monkeypatch):
    store = lo.LayoutStore(path)
    inside = threading.Event()
    release = threading.Event()
    real = os.replace

    def slow(source, target):
        inside.set()
        release.wait(5)
        return real(source, target)

    monkeypatch.setattr(os, "replace", slow)
    first = threading.Thread(target=store.set, args=(document(),))
    first.start()
    assert inside.wait(5)
    reader_done = threading.Event()
    threading.Thread(target=lambda: (store.get(), reader_done.set())).start()
    assert not reader_done.wait(0.2)  # a reader waits while a save is in progress: it never sees a half state
    release.set()
    first.join()
    assert reader_done.wait(5) and store.get() == document()


# --- review findings -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', "NaN"])
def test_parse_refuses_the_constants_python_accepts(raw):
    with pytest.raises(ValueError):
        lo.parse(raw)


def test_parse_reads_ordinary_json():
    assert lo.parse(b'{"a": [1, 2.5, null]}') == {"a": [1, 2.5, None]}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_number_in_settings_is_refused_even_from_python(value):
    bad(document([layout(items=[item(settings={"k": [value]})])]))


def test_a_file_with_nan_is_the_empty_document(path):
    text = json.dumps(document([layout(items=[item(settings={"k": 1})])])).replace(": 1", ": NaN")
    path.write_text(text, encoding="utf-8")
    assert lo.LayoutStore(path).get() == lo.empty()


def test_the_saved_file_is_strict_json(path):
    lo.LayoutStore(path).set(document([layout(items=[item(settings={"k": 1.5})])]))
    json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda name: pytest.fail(name))


def test_error_field_never_names_a_key_the_client_chose():
    doc = document()
    doc["layouts"][0]["items"][0]["SecretToken_abc"] = 1
    with pytest.raises(ValidationError) as raised:
        lo.validate(doc)
    assert lo.error_field(raised.value) == "layouts.items"
    with pytest.raises(ValidationError) as raised:
        lo.validate({**document(), "SecretToken_abc": 1})
    assert lo.error_field(raised.value) == "body"


def test_builtin_must_equal_the_layout_id():
    assert lo.validate(document([layout(lid="focus", builtin="focus")], active=None))
    bad(document([layout(lid="focus", builtin="overview")], active=None))
    bad(document([layout(lid="mine", builtin="focus")]))
