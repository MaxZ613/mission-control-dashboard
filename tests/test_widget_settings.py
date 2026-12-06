"""core.widget_settings: the per-widget schemas and the JSON file store. Every file lives under tmp_path."""

import json
import logging
import os
import threading

import pytest
from pydantic import ValidationError

from core import widget_settings as ws
from core.finance import TRACKED

BOSTON = {"name": "Boston, MA", "latitude": 42.37, "longitude": -71.11, "station": "KBOS"}
PARIS = {"name": "Paris, Île-de-France, France", "latitude": 48.85, "longitude": 2.35, "station": "LFPG"}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "dashboard-settings.json"


def stray_files(folder):
    return sorted(p.name for p in folder.iterdir() if p.name != "dashboard-settings.json")


# --- defaults equal today's behaviour ---------------------------------------------------------------------------------

def test_the_defaults_are_todays_behaviour():
    assert ws.defaults() == {"markets": {"symbols": list(TRACKED)}, "weather": {"location": BOSTON}}


def test_defaults_are_a_fresh_copy_each_time():
    first = ws.defaults()
    first["markets"]["symbols"].append("X")
    assert ws.defaults()["markets"]["symbols"] == list(TRACKED)


# --- markets schema ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "given, expected",
    [
        (["voo"], ["VOO"]),
        ([" schd ", "voo"], ["SCHD", "VOO"]),  # trimmed, upper-cased, order kept
        (["VOO", "voo", "VOO"], ["VOO"]),  # de-duplicated: the first one wins
        (["BRK-B", "^GSPC", "EURUSD=X", "BF.B"], ["BRK-B", "^GSPC", "EURUSD=X", "BF.B"]),
        (["A" * 12], ["A" * 12]),
        ([f"S{n}" for n in range(8)], [f"S{n}" for n in range(8)]),
    ],
)
def test_markets_symbols_are_cleaned(given, expected):
    assert ws.validate("markets", {"symbols": given}) == {"symbols": expected}


@pytest.mark.parametrize(
    "body",
    [
        {"symbols": []},
        {"symbols": [f"S{n}" for n in range(9)]},  # more than 8
        {"symbols": ["A B"]},
        {"symbols": ["A" * 13]},
        {"symbols": [""]},
        {"symbols": ["   "]},
        {"symbols": ["A/B"]},
        {"symbols": ["A\nB"]},
        {"symbols": [5]},
        {"symbols": [None]},
        {"symbols": "VOO"},
        {"symbols": None},
        {},
        {"symbols": ["VOO"], "extra": 1},
        [],
        "VOO",
        None,
    ],
    ids=lambda body: json.dumps(body)[:40],
)
def test_markets_invalid_bodies_are_refused(body):
    with pytest.raises(ValidationError):
        ws.validate("markets", body)


def test_nine_symbols_that_collapse_to_eight_are_fine():
    symbols = [f"S{n}" for n in range(8)] + ["s0"]
    assert len(ws.validate("markets", {"symbols": symbols})["symbols"]) == 8


# --- weather schema ---------------------------------------------------------------------------------------------------

def test_a_weather_location_round_trips_with_floats():
    assert ws.validate("weather", {"location": PARIS}) == {"location": PARIS}


def test_integers_are_accepted_as_coordinates_and_become_floats():
    value = ws.validate("weather", {"location": {"name": "Null Island", "latitude": 0, "longitude": 0}})
    assert value["location"] == {"name": "Null Island", "latitude": 0.0, "longitude": 0.0, "station": None}
    assert isinstance(value["location"]["latitude"], float)


@pytest.mark.parametrize("latitude, longitude", [(90, 180), (-90, -180), (89.999, 179.999)])
def test_coordinate_edges_that_are_allowed(latitude, longitude):
    ws.validate("weather", {"location": {"name": "x", "latitude": latitude, "longitude": longitude}})


@pytest.mark.parametrize(
    "latitude, longitude",
    [(90.001, 0), (-90.001, 0), (0, 180.001), (0, -180.001), (float("nan"), 0), (0, float("inf")), ("1", 2), (True, 2), (None, 2)],
)
def test_coordinates_out_of_range_or_not_numbers_are_refused(latitude, longitude):
    with pytest.raises(ValidationError):
        ws.validate("weather", {"location": {"name": "x", "latitude": latitude, "longitude": longitude}})


@pytest.mark.parametrize("name", ["", "   ", "x" * 81, "bad\x00name", "tab\tname", "line\nbreak", 5, None])
def test_names_that_are_empty_too_long_or_hold_control_characters_are_refused(name):
    with pytest.raises(ValidationError):
        ws.validate("weather", {"location": {"name": name, "latitude": 1, "longitude": 2}})


def test_a_name_of_exactly_eighty_characters_is_fine_and_is_trimmed():
    assert ws.validate("weather", {"location": {"name": " " + "x" * 80 + " ", "latitude": 1, "longitude": 2}})["location"]["name"] == "x" * 80


@pytest.mark.parametrize("station", ["KBOS", "LFPG", "A1B2", None])
def test_stations_that_are_allowed(station):
    value = ws.validate("weather", {"location": {"name": "x", "latitude": 1, "longitude": 2, "station": station}})
    assert value["location"]["station"] == station


@pytest.mark.parametrize("station", ["kbos", "KBO", "KBOSX", "KB S", "KB-S", "", 1234, ["KBOS"]])
def test_stations_that_are_not_icao_codes_are_refused(station):
    with pytest.raises(ValidationError):
        ws.validate("weather", {"location": {"name": "x", "latitude": 1, "longitude": 2, "station": station}})


@pytest.mark.parametrize("body", [{}, {"location": None}, {"location": {}}, {"location": {"name": "x"}}, {"place": BOSTON},
                                  {"location": {**BOSTON, "extra": 1}}, {"location": BOSTON, "extra": 1}])
def test_weather_bodies_with_missing_or_extra_parts_are_refused(body):
    with pytest.raises(ValidationError):
        ws.validate("weather", body)


def test_an_unknown_widget_is_unknown_widget():
    with pytest.raises(ws.UnknownWidget):
        ws.validate("nope", {})
    store = ws.SettingsStore(None)
    for call in (store.get, store.revision, store.snapshot, lambda w: store.set(w, {})):
        with pytest.raises(ws.UnknownWidget):
            call("nope")


def test_error_field_names_the_place_never_the_value():
    with pytest.raises(ValidationError) as raised:
        ws.validate("weather", {"location": {"name": "secret place", "latitude": 999, "longitude": 2}})
    assert ws.error_field(raised.value) == "location.latitude"
    with pytest.raises(ValidationError) as raised:
        ws.validate("markets", None)
    assert ws.error_field(raised.value) == "body"


# --- the store: defaults, round trip ----------------------------------------------------------------------------------

def test_a_missing_file_gives_the_defaults_and_creates_nothing(path):
    store = ws.SettingsStore(path)
    assert store.get_all() == ws.defaults() and not path.exists()


def test_set_then_get_then_reload_from_the_file(path):
    store = ws.SettingsStore(path)
    assert store.set("markets", {"symbols": ["aapl", "msft"]}) == {"symbols": ["AAPL", "MSFT"]}
    store.set("weather", {"location": PARIS})
    again = ws.SettingsStore(path)
    assert again.get("markets") == {"symbols": ["AAPL", "MSFT"]} and again.get("weather") == {"location": PARIS}
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "version": 1, "widgets": {"markets": {"symbols": ["AAPL", "MSFT"]}, "weather": {"location": PARIS}}}


def test_the_file_keeps_non_ascii_names_readable(path):
    ws.SettingsStore(path).set("weather", {"location": PARIS})
    assert "Île-de-France" in path.read_text(encoding="utf-8")


def test_get_returns_a_copy(path):
    store = ws.SettingsStore(path)
    store.get("markets")["symbols"].append("X")
    store.get_all()["weather"]["location"]["name"] = "changed"
    assert store.get("markets") == ws.defaults()["markets"] and store.get_all() == ws.defaults()
    store.snapshot("markets")[1]["symbols"].append("X")
    assert store.snapshot("markets")[1] == ws.defaults()["markets"]


def test_set_returns_a_copy_and_does_not_keep_the_callers_list(path):
    store = ws.SettingsStore(path)
    given = {"symbols": ["AAPL"]}
    saved = store.set("markets", given)
    given["symbols"].append("MSFT")
    saved["symbols"].append("MSFT")
    assert store.get("markets") == {"symbols": ["AAPL"]}


def test_a_memory_only_store_works_and_writes_nothing(tmp_path):
    store = ws.SettingsStore(None)
    store.set("markets", {"symbols": ["AAPL"]})
    assert store.get("markets") == {"symbols": ["AAPL"]} and list(tmp_path.iterdir()) == []


def test_the_revision_counts_saves_of_that_widget_only(path):
    store = ws.SettingsStore(path)
    assert (store.revision("markets"), store.revision("weather")) == (0, 0)
    store.set("markets", {"symbols": ["AAPL"]})
    store.set("markets", {"symbols": ["AAPL"]})  # even an identical save counts: a fetch in flight used the old object
    assert (store.revision("markets"), store.revision("weather")) == (2, 0)
    revision, value = store.snapshot("markets")
    assert (revision, value) == (2, {"symbols": ["AAPL"]})


# --- the store: bad files fall back to the defaults, without logging values --------------------------------------------

SECRET = "Secret Place Name"


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"\xff\xfe\x00bad bytes",
        b"[]",
        b"null",
        b'{"version": 2, "widgets": {}}',
        b'{"widgets": {}}',
        b'{"version": 1}',
        b'{"version": 1, "widgets": []}',
        b'{"version": true, "widgets": {}}',
    ],
)
def test_an_unusable_file_falls_back_to_the_defaults(path, content, caplog):
    path.write_bytes(content)
    with caplog.at_level(logging.INFO):
        store = ws.SettingsStore(path)
    assert store.get_all() == ws.defaults()
    assert path.read_bytes() == content  # reading never rewrites the file


@pytest.mark.parametrize("version", [2, 0, None, "1", True, 1.5])
def test_a_file_of_another_version_is_not_read_even_when_its_entries_look_valid(path, version):
    path.write_text(json.dumps({"version": version, "widgets": {"markets": {"symbols": ["AAPL"]}}}), encoding="utf-8")
    assert ws.SettingsStore(path).get("markets") == ws.defaults()["markets"]
    path.write_text(json.dumps({"widgets": {"markets": {"symbols": ["AAPL"]}}}), encoding="utf-8")
    assert ws.SettingsStore(path).get("markets") == ws.defaults()["markets"]
    path.write_text(json.dumps({"version": 1, "widgets": {"markets": {"symbols": ["AAPL"]}}}), encoding="utf-8")
    assert ws.SettingsStore(path).get("markets") == {"symbols": ["AAPL"]}


def test_one_bad_entry_does_not_spoil_the_others_and_nothing_private_is_logged(path, caplog):
    bad_location = {"name": SECRET, "latitude": 500, "longitude": 1}
    path.write_text(json.dumps({"version": 1, "widgets": {"markets": {"symbols": ["aapl"]}, "weather": {"location": bad_location}}}), encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        store = ws.SettingsStore(path)
    assert store.get("markets") == {"symbols": ["AAPL"]} and store.get("weather") == ws.defaults()["weather"]
    assert caplog.records and SECRET not in caplog.text and "500" not in caplog.text and "AAPL" not in caplog.text


def test_an_unreadable_file_is_the_defaults(path, monkeypatch, caplog):
    path.write_text("{}", encoding="utf-8")
    real = type(path).read_text

    def refuse(self, *args, **kwargs):
        if self == path:
            raise PermissionError(f"denied: {path}")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", refuse)
    with caplog.at_level(logging.DEBUG):
        assert ws.SettingsStore(path).get_all() == ws.defaults()
    assert str(path) not in caplog.text


def test_entries_for_widgets_this_version_does_not_know_survive_a_save(path):
    path.write_text(json.dumps({"version": 1, "widgets": {"future": {"a": 1}, "markets": {"symbols": ["AAPL"]}}}), encoding="utf-8")
    store = ws.SettingsStore(path)
    store.set("weather", {"location": PARIS})
    saved = json.loads(path.read_text(encoding="utf-8"))["widgets"]
    assert saved["future"] == {"a": 1} and saved["markets"] == {"symbols": ["AAPL"]} and saved["weather"] == {"location": PARIS}


# --- the store: writes -------------------------------------------------------------------------------------------------

def test_a_write_leaves_no_temporary_file(path, tmp_path):
    store = ws.SettingsStore(path)
    for n in range(3):
        store.set("markets", {"symbols": [f"S{n}"]})
    assert stray_files(tmp_path) == []


def test_a_write_goes_through_a_temp_file_in_the_same_folder_and_os_replace(path, monkeypatch):
    seen = []
    real = os.replace

    def spy(source, target):
        seen.append((os.path.dirname(source), os.path.basename(str(target)), os.path.exists(source)))
        return real(source, target)

    monkeypatch.setattr(os, "replace", spy)
    ws.SettingsStore(path).set("markets", {"symbols": ["AAPL"]})
    assert seen == [(str(path.parent), path.name, True)]


def test_a_failed_write_changes_nothing_not_the_file_not_the_memory_not_the_revision(path, tmp_path, monkeypatch, caplog):
    store = ws.SettingsStore(path)
    store.set("markets", {"symbols": ["AAPL"]})
    before = path.read_bytes()

    def broken(source, target):
        raise OSError(f"cannot write {SECRET}")

    monkeypatch.setattr(os, "replace", broken)
    with caplog.at_level(logging.DEBUG), pytest.raises(ws.SettingsUnwritable) as raised:
        store.set("markets", {"symbols": ["MSFT"]})
    assert str(raised.value) == "OSError" and SECRET not in caplog.text
    assert path.read_bytes() == before and store.get("markets") == {"symbols": ["AAPL"]} and store.revision("markets") == 1
    assert stray_files(tmp_path) == []  # the temp file is removed


def test_a_missing_folder_is_settings_unwritable_not_a_crash(tmp_path):
    store = ws.SettingsStore(tmp_path / "no-such-folder" / "dashboard-settings.json")
    with pytest.raises(ws.SettingsUnwritable):
        store.set("markets", {"symbols": ["AAPL"]})
    assert store.get("markets") == ws.defaults()["markets"]


def test_a_sharing_violation_is_retried_then_succeeds(path, monkeypatch):
    real = os.replace
    calls = []

    def flaky(source, target):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("busy")
        return real(source, target)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(ws, "RETRY_DELAY_S", 0)
    ws.SettingsStore(path).set("markets", {"symbols": ["AAPL"]})
    assert len(calls) == 3 and json.loads(path.read_text(encoding="utf-8"))["widgets"]["markets"] == {"symbols": ["AAPL"]}


def test_a_permanent_sharing_violation_gives_up_after_the_attempts(path, tmp_path, monkeypatch):
    calls = []

    def busy(source, target):
        calls.append(1)
        raise PermissionError("busy")

    monkeypatch.setattr(os, "replace", busy)
    monkeypatch.setattr(ws, "RETRY_DELAY_S", 0)
    store = ws.SettingsStore(path)
    with pytest.raises(ws.SettingsUnwritable):
        store.set("markets", {"symbols": ["AAPL"]})
    assert len(calls) == ws.RETRY_ATTEMPTS and stray_files(tmp_path) == [] and not path.exists()


def test_an_invalid_value_never_reaches_the_file(path):
    store = ws.SettingsStore(path)
    with pytest.raises(ValidationError):
        store.set("markets", {"symbols": []})
    assert not path.exists() and store.revision("markets") == 0


def test_concurrent_saves_never_corrupt_the_file_and_the_last_state_is_consistent(path):
    store = ws.SettingsStore(path)
    errors = []

    def worker(n):
        try:
            for k in range(15):
                store.set("markets", {"symbols": [f"T{n}X{k}"]})
                store.set("weather", {"location": {**PARIS, "name": f"Place {n} {k}"}})
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    on_disk = json.loads(path.read_text(encoding="utf-8"))["widgets"]
    assert on_disk == store.get_all()  # the file holds exactly what memory holds
    assert (store.revision("markets"), store.revision("weather")) == (60, 60)
    assert ws.SettingsStore(path).get_all() == on_disk


def test_the_lock_is_held_during_the_write(path, monkeypatch):
    store = ws.SettingsStore(path)
    inside = threading.Event()
    release = threading.Event()
    real = os.replace

    def slow(source, target):
        inside.set()
        release.wait(5)
        return real(source, target)

    monkeypatch.setattr(os, "replace", slow)
    first = threading.Thread(target=store.set, args=("markets", {"symbols": ["AAA"]}))
    first.start()
    assert inside.wait(5)
    reader_done = threading.Event()
    threading.Thread(target=lambda: (store.get("markets"), reader_done.set())).start()
    assert not reader_done.wait(0.2)  # a reader waits while a save is in progress: it never sees a half state
    release.set()
    first.join()
    assert reader_done.wait(5) and store.get("markets") == {"symbols": ["AAA"]}
