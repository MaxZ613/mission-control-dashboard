import copy
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import children
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from core.cache import Cache, CacheEntry, merge_finance, to_iso

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 11, 12, 22, 40, tzinfo=timezone.utc)
NOW = T0 + timedelta(minutes=10)
NOW_ISO = "2026-11-12T22:50:00Z"
OLD_ISO = "2026-11-12T22:40:00Z"


class FakeClock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


# --- Cache -------------------------------------------------------------------------------------------------

def test_a_success_is_stored_and_read_back_per_key():
    clock = FakeClock()
    cache = Cache(clock)
    assert cache.get("nope") is None and cache.keys() == []
    returned = cache.set_success("a", {"t": 1})
    cache.set_failure("b", "x")
    cache.set_failure("a", "y")  # a failure on one key never touches another
    assert returned == CacheEntry(data={"t": 1}, fetched_at=T0, stale=False, error=None)
    assert cache.get("b").data is None and cache.get("a").data == {"t": 1} and sorted(cache.keys()) == ["a", "b"]
    with pytest.raises(Exception):
        returned.stale = True  # entries are frozen
    default = Cache()
    default.set_success("k", {})
    assert default.get("k").fetched_at.utcoffset() == timedelta(0)  # the default clock is aware UTC


def test_failures_keep_the_data_and_fetched_at_and_a_success_clears_them():
    clock = FakeClock()
    cache = Cache(clock)
    cache.set_success("k", {"v": 1})
    clock.advance(minutes=5)
    cache.set_failure("k", "first")
    cache.set_failure("k", "second")
    assert cache.get("k") == CacheEntry(data={"v": 1}, fetched_at=T0, stale=True, error="second")
    clock.advance(minutes=1)
    cache.set_success("k", {"v": 2})
    assert cache.get("k") == CacheEntry(data={"v": 2}, fetched_at=T0 + timedelta(minutes=6), stale=False, error=None)


def test_a_failure_with_no_prior_success_has_no_data():
    cache = Cache(FakeClock())
    assert cache.set_failure("k", "never worked") == CacheEntry(data=None, fetched_at=None, stale=True, error="never worked")
    assert cache.get("k") == CacheEntry(data=None, fetched_at=None, stale=True, error="never worked")


@pytest.mark.parametrize("error, stale", [("VOO: bad", True), (None, False)])
def test_set_partial_is_stale_exactly_when_it_has_an_error(error, stale):
    clock = FakeClock()
    cache = Cache(clock)
    cache.set_failure("k", "old")
    clock.advance(seconds=30)
    cache.set_partial("k", {"v": 2}, error)
    assert cache.get("k") == CacheEntry(data={"v": 2}, fetched_at=T0 + timedelta(seconds=30), stale=stale, error=error)


@pytest.mark.parametrize("had_success", [True, False])
def test_set_failure_with_data_replaces_the_data_but_never_moves_fetched_at(had_success):
    clock = FakeClock()
    cache = Cache(clock)
    if had_success:
        cache.set_success("k", {"v": 1})
        clock.advance(hours=2)
    new = {"v": "flagged"}
    cache.set_failure("k", "boom", data=new)
    new["v"] = "mutated after"
    assert cache.get("k") == CacheEntry(
        data={"v": "flagged"}, fetched_at=T0 if had_success else None, stale=True, error="boom"
    )


def test_the_cache_stores_and_returns_copies_so_nobody_can_change_it_from_outside():
    cache = Cache(FakeClock())
    data = {"nested": {"list": [1, 2]}}
    returned = cache.set_success("k", data)
    data["nested"]["list"].append("input")  # mutating what was stored
    returned.data["nested"]["list"].append("returned")  # mutating what a setter returned
    got = cache.get("k")
    got.data["nested"]["list"].append("got")  # mutating what get returned
    cache.set_failure("k", "x").data["nested"]["list"].append("failure")
    assert cache.get("k").data == {"nested": {"list": [1, 2]}}
    partial = {"nested": [1]}
    cache.set_partial("p", partial, "err")
    partial["nested"].append(2)
    assert cache.get("p").data == {"nested": [1]}


def test_thread_safety_mixed_operations():
    cache = Cache()
    errors: list[BaseException] = []
    keys = ["a", "b"]
    start = threading.Barrier(8)

    def worker(n):
        try:
            start.wait(timeout=5)
            for i in range(500):
                key = keys[(n + i) % 2]
                op = (n + i) % 3
                if op == 0:
                    cache.set_success(key, {"key": key, "vals": [i] * 20})
                elif op == 1:
                    cache.set_failure(key, f"err-{n}-{i}")
                else:
                    entry = cache.get(key)
                    if entry is None:
                        continue
                    # an entry is either a success (not stale, no error) or a failure (stale + error)
                    assert (not entry.stale) == (entry.error is None), entry
                    if entry.data is not None:
                        assert entry.fetched_at is not None
                        assert len(set(entry.data["vals"])) == 1 and entry.data["key"] == key
                    else:
                        assert entry.fetched_at is None and entry.stale
        except BaseException as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert errors == []


# --- to_iso ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value, expected",
    [
        (T0, "2026-11-12T22:40:00Z"),
        (datetime(2026, 11, 12, 17, 40, tzinfo=timezone(timedelta(hours=-5))), "2026-11-12T22:40:00Z"),
        (T0.replace(microsecond=250000), "2026-11-12T22:40:00.250000Z"),
        (None, None),
    ],
)
def test_to_iso(value, expected):
    assert to_iso(value) == expected


def test_to_iso_rejects_a_naive_datetime():
    with pytest.raises(ValueError):
        to_iso(datetime(2026, 11, 12, 22, 40))


# --- merge_finance -------------------------------------------------------------------------------------------------

def payload(symbol, price=100.0):
    return {"symbol": symbol, "price": price, "history": [price, price + 1]}


def stored(symbol, price=100.0, stale=False, error=None, fetched_at=OLD_ISO):
    return {**payload(symbol, price), "stale": stale, "fetched_at": fetched_at, "error": error}


def fresh(symbol, price):
    return {**payload(symbol, price), "stale": False, "fetched_at": NOW_ISO, "error": None}


def ok(*pairs):
    return {"tickers": {s: payload(s, p) for s, p in pairs}, "errors": {}}


MERGE_CASES = [
    pytest.param(None, ok(("VOO", 5.0)), {"tickers": {"VOO": fresh("VOO", 5.0)}, "unavailable": {}}, id="fresh-symbol"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO", 1.0, stale=True, error="old", fetched_at="2026-11-12T20:00:00Z")}}, ok(("VOO", 9.0)),
        {"tickers": {"VOO": fresh("VOO", 9.0)}, "unavailable": {}}, id="success-replaces-a-stale-entry"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO", 1.0)}}, {"tickers": {}, "errors": {"VOO": "fast_info failed: KeyError"}},
        {"tickers": {"VOO": stored("VOO", 1.0, stale=True, error="fast_info failed: KeyError", fetched_at=OLD_ISO)}, "unavailable": {}},
        id="error-keeps-the-old-payload-and-fetched_at"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO")}}, {"tickers": {"VOO": payload("VOO")}, "errors": {"SCHD": "last_price invalid"}},
        {"tickers": {"VOO": fresh("VOO", 100.0)}, "unavailable": {"SCHD": "last_price invalid"}}, id="never-succeeded-is-unavailable"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "first"}}, {"tickers": {}, "errors": {"SCHD": "second"}},
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "second"}}, id="unavailable-reason-follows-the-latest-error"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "first"}}, ok(("SCHD", 30.0)),
        {"tickers": {"VOO": stored("VOO"), "SCHD": fresh("SCHD", 30.0)}, "unavailable": {}}, id="unavailable-clears-on-success"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "still down"}}, ok(("VOO", 100.0)),
        {"tickers": {"VOO": fresh("VOO", 100.0)}, "unavailable": {"SCHD": "still down"}}, id="unavailable-survives-an-unmentioned-round"),
    pytest.param(
        {"tickers": {"SCHD": stored("SCHD", 30.0, stale=True, error="old", fetched_at="2026-11-12T20:00:00Z")}}, ok(("VOO", 100.0)),
        {"tickers": {"SCHD": stored("SCHD", 30.0, stale=True, error="old", fetched_at="2026-11-12T20:00:00Z"),
                     "VOO": fresh("VOO", 100.0)}, "unavailable": {}}, id="symbol-in-neither-is-kept-unchanged"),
    pytest.param(
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "old reason"}}, {"tickers": {}, "errors": {}},
        {"tickers": {"VOO": stored("VOO")}, "unavailable": {"SCHD": "old reason"}}, id="empty-result-keeps-previous"),
    pytest.param({"tickers": {"VOO": stored("VOO")}}, {"tickers": {}, "errors": {}},
                 {"tickers": {"VOO": stored("VOO")}, "unavailable": {}}, id="previous-without-an-unavailable-key"),
    pytest.param(None, {"tickers": {}, "errors": {"VOO": "x", "SCHD": "y"}}, None, id="nothing-to-show-from-errors-only"),
    pytest.param(None, {"tickers": {}, "errors": {}}, None, id="nothing-to-show-from-nothing"),
    pytest.param({"tickers": {}}, {"tickers": {}, "errors": {}}, None, id="empty-previous-tickers"),
]


@pytest.mark.parametrize("previous, result, expected", MERGE_CASES)
def test_merge_finance(previous, result, expected):
    assert merge_finance(previous, result, NOW) == expected


def test_merge_finance_is_pure_and_its_output_shares_nothing_with_its_inputs():
    previous = {"tickers": {"VOO": stored("VOO", 1.0), "SCHD": stored("SCHD", 2.0)}, "unavailable": {"QQQ": "x"}}
    result = {"tickers": {"SCHD": payload("SCHD", 3.0)}, "errors": {"VOO": "bad"}}
    previous_before, result_before = copy.deepcopy(previous), copy.deepcopy(result)
    merged = merge_finance(previous, result, NOW)
    assert previous == previous_before and result == result_before
    merged["tickers"]["VOO"]["history"].append(99)
    merged["tickers"]["SCHD"]["history"].append(99)
    merged["unavailable"]["QQQ"] = "changed"
    assert previous == previous_before and result == result_before


def test_merge_finance_rejects_a_naive_now():
    with pytest.raises(ValueError):
        merge_finance(None, ok(("VOO", 1.0)), datetime(2026, 1, 1))


# --- property tests: merging a sequence of rounds ----------------------------------------------------------------------

SYMBOLS = ["VOO", "SCHD", "QQQ"]
round_strategy = st.fixed_dictionaries({s: st.sampled_from(["ok", "error", "absent"]) for s in SYMBOLS})


def round_result(outcome, index):
    return {
        "tickers": {s: payload(s, float(index + 1)) for s, o in outcome.items() if o == "ok"},
        "errors": {s: f"err-{index}" for s, o in outcome.items() if o == "error"},
    }


@settings(max_examples=300, deadline=None)
@given(rounds=st.lists(round_strategy, min_size=1, max_size=12))
def test_property_merge_sequence(rounds):
    stored_data = None
    last_ok_time: dict[str, datetime] = {}
    stale_model: dict[str, bool] = {}
    for index, outcome in enumerate(rounds):
        now = T0 + timedelta(minutes=index)
        stored_data = merge_finance(stored_data, round_result(outcome, index), now)
        for s, o in outcome.items():
            if o == "ok":
                last_ok_time[s] = now
                stale_model[s] = False
            elif o == "error" and s in last_ok_time:
                stale_model[s] = True
        if not last_ok_time:
            assert stored_data is None
            continue
        tickers = stored_data["tickers"]
        assert set(tickers) == set(last_ok_time)  # everything that ever succeeded stays; nothing else appears
        for s, entry in tickers.items():
            assert entry["stale"] == stale_model[s] and entry["fetched_at"] == to_iso(last_ok_time[s])
            assert (entry["error"] is not None) == entry["stale"]
            if outcome[s] == "error":
                assert entry["stale"] is True and entry["error"] == f"err-{index}"
            if outcome[s] == "ok":
                assert entry["price"] == float(index + 1)
        # symbols that failed and never succeeded are listed as unavailable, never in both places
        assert not set(tickers) & set(stored_data["unavailable"])
        assert set(tickers) | set(stored_data["unavailable"]) <= set(SYMBOLS)


# --- isolation ----------------------------------------------------------------------------------------------------------------

def test_core_cache_imports_no_framework():
    code = (
        "import core.cache, sys; "
        "assert 'fastapi' not in sys.modules; assert 'starlette' not in sys.modules; "
        "assert 'customtkinter' not in sys.modules"
    )
    result = children.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# ---- versions and the change callback (the signal /api/stream is built on) ----

WRITES = {
    "success": lambda cache, key: cache.set_success(key, {"v": 1}),
    "partial": lambda cache, key: cache.set_partial(key, {"v": 1}, "half"),
    "failure": lambda cache, key: cache.set_failure(key, "boom"),
}


@pytest.mark.parametrize("write", WRITES)
def test_every_kind_of_write_bumps_that_keys_version_and_reports_it(write):
    seen = []
    cache = Cache(on_change=lambda key, version: seen.append((key, version)))
    assert cache.version("w") == 0 and cache.get_versioned("w") == (None, 0)
    WRITES[write](cache, "w")
    WRITES[write](cache, "w")
    WRITES["success"](cache, "f")
    assert (cache.version("w"), cache.version("f")) == (2, 1)
    assert seen == [("w", 1), ("w", 2), ("f", 1)]
    entry, version = cache.get_versioned("w")
    assert version == 2 and entry == cache.get("w")


def test_get_versioned_returns_a_copy():
    cache = Cache()
    cache.set_success("w", {"nested": [1]})
    entry, _ = cache.get_versioned("w")
    entry.data["nested"].append(2)
    assert cache.get("w").data == {"nested": [1]}


def test_the_callback_runs_after_the_lock_is_released():
    reads = []
    cache = Cache(on_change=lambda key, version: reads.append((cache.get(key), cache.version(key), cache.get_versioned(key)[1])))
    done = threading.Thread(target=lambda: cache.set_success("w", {"v": 1}), daemon=True)
    done.start()
    done.join(timeout=5)
    assert not done.is_alive(), "the callback deadlocked on the cache lock"
    entry, version, versioned = reads[0]
    assert entry.data == {"v": 1} and version == versioned == 1


def test_a_failing_callback_is_logged_and_the_write_still_counts(caplog):
    def boom(key, version):
        raise RuntimeError("subscriber bug")

    cache = Cache(on_change=boom)
    with caplog.at_level("ERROR", logger="core.cache"):
        entry = cache.set_success("w", {"v": 1})
    assert entry.data == {"v": 1} and cache.get("w").data == {"v": 1} and cache.version("w") == 1
    assert [r.levelname for r in caplog.records] == ["ERROR"]


def test_the_public_utc_now_is_timezone_aware_and_is_the_default_clock():
    from core.cache import utc_now

    assert utc_now().utcoffset() == timedelta(0)
    cache = Cache()
    cache.set_success("w", {})
    assert abs((cache.get("w").fetched_at - utc_now()).total_seconds()) < 5


# --- invalidate (widget settings changed: what is cached belongs to the old settings) ------------------------------

def test_invalidate_drops_the_data_and_the_time_marks_it_stale_and_bumps_the_version():
    seen = []
    cache = Cache(FakeClock(), on_change=lambda key, version: seen.append((key, version)))
    cache.set_success("finance", {"tickers": {"VOO": {}}})
    assert cache.invalidate("finance", "settings changed") is True
    entry = cache.get("finance")
    assert (entry.data, entry.fetched_at, entry.stale, entry.error) == (None, None, True, "settings changed")
    assert cache.version("finance") == 2 and seen == [("finance", 1), ("finance", 2)]


def test_invalidate_of_a_key_that_was_never_written_does_nothing():
    seen = []
    cache = Cache(FakeClock(), on_change=lambda key, version: seen.append(key))
    assert cache.invalidate("finance", "x") is False
    assert cache.get("finance") is None and cache.version("finance") == 0 and seen == []


def test_invalidate_leaves_other_keys_alone_and_the_next_success_replaces_it():
    cache = Cache(FakeClock())
    cache.set_success("weather", {"t": 1})
    cache.set_success("finance", {"t": 2})
    cache.invalidate("finance", "x")
    assert cache.get("weather").data == {"t": 1}
    cache.set_success("finance", {"t": 3})
    entry = cache.get("finance")
    assert entry.data == {"t": 3} and entry.stale is False and entry.error is None


# --- update_data and discard (stage 2 G5: a union change adjusts a payload; a place that leaves loses its entry) ------------


def test_update_data_replaces_only_the_data_and_keeps_time_stale_and_error():
    clock = FakeClock()
    cache = Cache(clock)
    cache.set_partial("finance", {"tickers": {"A": 1, "B": 2}}, "A: boom")
    before = cache.get("finance")
    clock.advance(minutes=5)
    assert cache.update_data("finance", lambda data: {"tickers": {"A": data["tickers"]["A"]}}) is True
    entry = cache.get("finance")
    assert entry.data == {"tickers": {"A": 1}}
    assert (entry.fetched_at, entry.stale, entry.error) == (before.fetched_at, True, "A: boom")


def test_update_data_bumps_the_version_and_notifies():
    seen = []
    cache = Cache(FakeClock(), on_change=lambda key, version: seen.append((key, version)))
    cache.set_success("finance", {"a": 1})
    cache.update_data("finance", lambda data: {**data, "b": 2})
    assert cache.version("finance") == 2 and seen == [("finance", 1), ("finance", 2)]


def test_update_data_hands_the_function_a_copy_of_the_data():
    cache = Cache(FakeClock())
    cache.set_success("finance", {"list": [1]})

    def change(data):
        data["list"].append(2)
        return data

    cache.update_data("finance", change)
    assert cache.get("finance").data == {"list": [1, 2]}


def test_a_change_that_fails_halfway_leaves_the_cached_data_untouched():
    cache = Cache(FakeClock())
    cache.set_success("finance", {"list": [1]})

    def change(data):
        data["list"].append(2)  # edits what it was given, then fails
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        cache.update_data("finance", change)
    assert cache.get("finance").data == {"list": [1]} and cache.version("finance") == 1


def test_update_data_of_a_missing_key_or_one_without_data_writes_nothing():
    seen = []
    cache = Cache(FakeClock(), on_change=lambda key, version: seen.append(key))
    assert cache.update_data("finance", lambda data: data) is False
    cache.set_failure("finance", "down")  # an entry with no data
    seen.clear()
    assert cache.update_data("finance", lambda data: {"x": 1}) is False
    assert cache.get("finance").data is None and cache.version("finance") == 1 and seen == []


def test_discard_forgets_the_entry_and_its_version_and_leaves_other_keys():
    cache = Cache(FakeClock())
    cache.set_success("weather:1_2", {"t": 1})
    cache.set_success("weather:3_4", {"t": 2})
    assert cache.discard("weather:1_2") is True
    assert cache.get("weather:1_2") is None and cache.version("weather:1_2") == 0
    assert cache.keys() == ["weather:3_4"]


def test_discard_of_a_missing_key_is_false_and_does_not_notify():
    seen = []
    cache = Cache(FakeClock(), on_change=lambda key, version: seen.append(key))
    assert cache.discard("nope") is False and seen == []
