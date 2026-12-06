"""core/union.py: what the backend fetches, derived from the saved layouts (stage 2 G5). Pure functions, no app."""

import pytest

from core.union import (
    MAX_FINANCE_SYMBOLS,
    MAX_WEATHER_LOCATIONS,
    UnionState,
    card_location,
    card_symbols,
    default_key_of,
    finance_union,
    key_of,
    layout_order,
    location_key,
    weather_union,
)

BOSTON = {"name": "Boston, MA", "latitude": 42.37, "longitude": -71.11, "station": "KBOS"}
DEFAULT = ["VOO", "SCHD"]


def markets(item_id, symbols=None, **extra):
    item = {"id": item_id, "widget": "markets", "x": 0, "y": 0, "w": 4, "h": 4, **extra}
    if symbols is not None:
        item["settings"] = {"symbols": symbols}
    return item


def weather(item_id, location=None, **extra):
    item = {"id": item_id, "widget": "weather", "x": 0, "y": 0, "w": 3, "h": 4, **extra}
    if location is not None:
        item["settings"] = {"location": location}
    return item


def place(name, latitude, longitude, station=None):
    return {"name": name, "latitude": latitude, "longitude": longitude, "station": station}


def doc(*layouts, active=None):
    return {"version": 2, "active": active, "layouts": [{"id": lid, "name": lid, "hint": "", "items": list(items)} for lid, items in layouts]}


# --- location_key: the frontend computes the same expression (the vectors are in the frontend's test too) -----------------

KEY_VECTORS = [
    (42.37, -71.11, "4237_-7111"),
    (48.8534, 2.3488, "4885_235"),
    (0, 0, "0_0"),
    (-0.004, 0.004, "0_0"),
    (-0.006, 0.006, "-1_1"),
    (42.375, -71.115, "4238_-7111"),  # exactly representable ties round half up, as JavaScript's Math.floor(x * 100 + 0.5)
    (-33.8688, 151.2093, "-3387_15121"),
    (90, 180, "9000_18000"),
    (-90, -180, "-9000_-18000"),
]


@pytest.mark.parametrize(("latitude", "longitude", "key"), KEY_VECTORS)
def test_location_key_is_the_coordinates_in_hundredths_rounded_half_up(latitude, longitude, key):
    assert location_key(latitude, longitude) == key


def test_key_of_reads_a_location():
    assert key_of(BOSTON) == "4237_-7111"


def test_two_places_a_few_metres_apart_share_a_key_and_far_ones_do_not():
    assert location_key(42.3701, -71.1101) == location_key(42.3699, -71.1099)
    assert location_key(42.37, -71.11) != location_key(42.39, -71.11)


# --- layout_order -----------------------------------------------------------------------------------------------------------


def test_the_active_layout_comes_first_then_the_rest_in_document_order():
    document = doc(("a", []), ("b", []), ("c", []), active="c")
    assert [layout["id"] for layout in layout_order(document)] == ["c", "a", "b"]


def test_no_active_layout_keeps_document_order_and_an_unknown_active_id_too():
    assert [layout["id"] for layout in layout_order(doc(("a", []), ("b", [])))] == ["a", "b"]
    assert [layout["id"] for layout in layout_order(doc(("a", []), ("b", []), active="gone"))] == ["a", "b"]


def test_recency_puts_the_most_recently_saved_first_after_the_active_one_and_ties_keep_document_order():
    document = doc(("a", []), ("b", []), ("c", []), ("d", []), active="a")
    assert [layout["id"] for layout in layout_order(document, {"b": 1, "c": 5, "d": 5})] == ["a", "c", "d", "b"]
    assert [layout["id"] for layout in layout_order(document, {})] == ["a", "b", "c", "d"]


def test_the_active_layout_stays_first_whatever_its_recency():
    document = doc(("a", []), ("b", []), active="a")
    assert [layout["id"] for layout in layout_order(document, {"b": 9, "a": 1})] == ["a", "b"]


# --- card_symbols / card_location -------------------------------------------------------------------------------------------


def test_a_card_without_settings_follows_the_default_symbols():
    assert card_symbols(markets("m"), DEFAULT) == DEFAULT


def test_a_card_with_settings_follows_its_own_symbols_cleaned_like_the_settings():
    assert card_symbols(markets("m", [" aapl", "msft", "AAPL"]), DEFAULT) == ["AAPL", "MSFT"]


@pytest.mark.parametrize("bad", [[], ["bad symbol!"], list("ABCDEFGHI"), "AAPL", None, 5, [1, 2]])
def test_a_card_with_invalid_symbols_uses_the_default(bad):
    item = markets("m")
    item["settings"] = {"symbols": bad}
    assert card_symbols(item, DEFAULT) == DEFAULT


def test_settings_of_the_wrong_kind_use_the_default():
    item = markets("m")
    item["settings"] = {"location": BOSTON}  # another widget's shape (extra keys are refused)
    assert card_symbols(item, DEFAULT) == DEFAULT


def test_card_symbols_returns_a_copy_of_the_default():
    default = ["VOO"]
    got = card_symbols(markets("m"), default)
    got.append("X")
    assert default == ["VOO"]


def test_a_weather_card_without_settings_shows_the_default_location_with_its_station():
    assert card_location(weather("w"), BOSTON) == BOSTON


def test_a_weather_card_with_a_place_shows_it_and_the_clients_station_is_dropped():
    paris = place("Paris", 48.85, 2.35, "LFPG")
    got = card_location(weather("w", paris), BOSTON)
    assert got == {"name": "Paris", "latitude": 48.85, "longitude": 2.35, "station": None}


def test_a_card_on_the_default_place_keeps_the_defaults_station():
    near = place("Home", 42.3701, -71.1101, "ZZZZ")  # same hundredths as the default
    assert card_location(weather("w", near), BOSTON) == BOSTON


@pytest.mark.parametrize("bad", [{"name": "x"}, {"name": "", "latitude": 1, "longitude": 1}, {"name": "x", "latitude": 99, "longitude": 1}, "Paris", None])
def test_a_card_with_an_invalid_place_uses_the_default(bad):
    item = weather("w")
    item["settings"] = {"location": bad}
    assert card_location(item, BOSTON) == BOSTON


def test_card_location_returns_a_copy_of_the_default():
    got = card_location(weather("w"), BOSTON)
    got["name"] = "changed"
    assert BOSTON["name"] == "Boston, MA"


# --- finance_union ----------------------------------------------------------------------------------------------------------


def test_no_layouts_means_the_default_symbols():
    assert finance_union(doc(), DEFAULT) == (DEFAULT, [])


def test_two_cards_union_their_symbols_deduplicated_in_the_order_met():
    document = doc(("a", [markets("m1", ["AAPL", "MSFT"]), markets("m2", ["MSFT", "GOOG"])]))
    assert finance_union(document, DEFAULT) == (["AAPL", "MSFT", "GOOG", "VOO", "SCHD"], [])


def test_the_active_layouts_cards_come_first():
    document = doc(("a", [markets("m1", ["AAA"])]), ("b", [markets("m2", ["BBB"])]), active="b")
    assert finance_union(document, [])[0] == ["BBB", "AAA"]


def test_cards_of_every_layout_count_not_only_the_active_one():
    document = doc(("a", [markets("m1", ["AAA"])]), ("b", [markets("m2", ["BBB"])]), active="a")
    assert set(finance_union(document, [])[0]) == {"AAA", "BBB"}


def test_a_card_without_settings_adds_the_default_at_its_place():
    document = doc(("a", [markets("m1", ["AAA"]), markets("m2"), markets("m3", ["CCC"])]))
    assert finance_union(document, ["DDD"])[0] == ["AAA", "DDD", "CCC"]


def test_only_markets_cards_count():
    document = doc(("a", [weather("w", BOSTON), {"id": "n", "widget": "news", "x": 0, "y": 0, "w": 3, "h": 3, "settings": {"symbols": ["NOPE"]}}]))
    assert finance_union(document, DEFAULT) == (DEFAULT, [])


def test_the_cap_is_sixteen_and_the_rest_are_reported_in_the_order_met():
    assert MAX_FINANCE_SYMBOLS == 16
    names = [f"S{n:02d}" for n in range(20)]
    document = doc(("a", [markets(f"m{n}", names[n * 4 : n * 4 + 4]) for n in range(5)]))
    symbols, capped = finance_union(document, DEFAULT)
    assert symbols == names[:16] and capped == names[16:]


def test_exactly_sixteen_is_not_capped_and_the_default_does_not_fit_in():
    names = [f"S{n:02d}" for n in range(16)]
    document = doc(("a", [markets("m1", names[:8]), markets("m2", names[8:])]))
    assert finance_union(document, DEFAULT) == (names, [])


def test_the_default_fills_only_the_room_that_is_left_and_is_never_reported_as_capped():
    names = [f"S{n:02d}" for n in range(15)]
    document = doc(("a", [markets("m1", names[:8]), markets("m2", names[8:])]))
    symbols, capped = finance_union(document, ["VOO", "SCHD"])
    assert symbols == [*names, "VOO"] and capped == []


def test_a_symbol_met_again_after_it_was_capped_stays_capped_once():
    names = [f"S{n:02d}" for n in range(16)]
    document = doc(("a", [markets("m1", names[:8]), markets("m2", names[8:]), markets("m3", ["LATE", "LATE"]), markets("m4", ["LATE"])]))
    assert finance_union(document, [])[1] == ["LATE"]


def test_a_smaller_cap_can_be_asked_for():
    document = doc(("a", [markets("m1", ["A", "B", "C"])]))
    assert finance_union(document, [], cap=2) == (["A", "B"], ["C"])


def test_a_layout_that_is_not_in_the_document_contributes_nothing():
    before = doc(("a", [markets("m1", ["AAA"])]), ("b", [markets("m2", ["BBB"])]))
    after = doc(("a", [markets("m1", ["AAA"])]))
    assert "BBB" in finance_union(before, [])[0] and "BBB" not in finance_union(after, [])[0]


# --- weather_union ----------------------------------------------------------------------------------------------------------


def test_no_cards_means_the_default_location_alone():
    assert weather_union(doc(), BOSTON) == ([BOSTON], [])


def test_each_distinct_place_once_and_the_first_card_names_it():
    paris, again = place("Paris", 48.85, 2.35), place("Paris, France", 48.8501, 2.3499)
    document = doc(("a", [weather("w1", paris), weather("w2", again), weather("w3")]))
    locations, capped = weather_union(document, BOSTON)
    assert [loc["name"] for loc in locations] == ["Paris", "Boston, MA"] and capped == []


def test_the_default_place_is_added_after_the_cards_when_there_is_room():
    document = doc(("a", [weather("w1", place("Paris", 48.85, 2.35))]))
    assert [loc["name"] for loc in weather_union(document, BOSTON)[0]] == ["Paris", "Boston, MA"]


def test_the_cap_is_four_places_and_the_keys_of_the_rest_are_reported():
    assert MAX_WEATHER_LOCATIONS == 4
    places = [place(f"P{n}", 10.0 + n, 20.0 + n) for n in range(6)]
    document = doc(("a", [weather(f"w{n}", p) for n, p in enumerate(places)]))
    locations, capped = weather_union(document, BOSTON)
    assert [loc["name"] for loc in locations] == ["P0", "P1", "P2", "P3"]
    assert capped == [key_of(places[4]), key_of(places[5])]


def test_a_full_set_of_cards_leaves_no_room_for_the_default_and_it_is_not_reported():
    places = [place(f"P{n}", 10.0 + n, 20.0 + n) for n in range(4)]
    locations, capped = weather_union(doc(("a", [weather(f"w{n}", p) for n, p in enumerate(places)])), BOSTON)
    assert len(locations) == 4 and "Boston, MA" not in [loc["name"] for loc in locations] and capped == []


def test_the_active_layout_is_served_first_then_the_most_recently_saved():
    p = [place(f"P{n}", 10.0 + 5 * n, 20.0) for n in range(5)]
    document = doc(("a", [weather("w0", p[0]), weather("w1", p[1])]), ("b", [weather("w2", p[2]), weather("w3", p[3])]),
                   ("c", [weather("w4", p[4])]), active="b")
    locations, capped = weather_union(document, BOSTON, {"a": 1, "c": 2})
    assert [loc["name"] for loc in locations] == ["P2", "P3", "P4", "P0"] and capped == [key_of(p[1])]


def test_without_recency_the_other_layouts_follow_document_order():
    p = [place(f"P{n}", 10.0 + 5 * n, 20.0) for n in range(3)]
    document = doc(("a", [weather("w0", p[0])]), ("b", [weather("w1", p[1])]), ("c", [weather("w2", p[2])]))
    assert [loc["name"] for loc in weather_union(document, BOSTON)[0]] == ["P0", "P1", "P2", "Boston, MA"]


def test_a_card_without_settings_uses_the_default_place_with_its_station():
    document = doc(("a", [weather("w0"), weather("w1", place("Paris", 48.85, 2.35, "LFPG"))]))
    locations, _ = weather_union(document, BOSTON)
    assert locations[0] == BOSTON and locations[1]["station"] is None


def test_weather_union_returns_copies():
    locations, _ = weather_union(doc(), BOSTON)
    locations[0]["name"] = "changed"
    assert BOSTON["name"] == "Boston, MA"


def test_a_smaller_weather_cap_can_be_asked_for():
    document = doc(("a", [weather("w0", place("A", 1, 1)), weather("w1", place("B", 2, 2))]))
    locations, capped = weather_union(document, BOSTON, cap=1)
    assert [loc["name"] for loc in locations] == ["A"] and capped == [location_key(2, 2)]


def test_a_deleted_layouts_places_are_not_fetched():
    before = doc(("a", [weather("w0", place("A", 1, 1))]), ("b", [weather("w1", place("B", 2, 2))]))
    after = doc(("a", [weather("w0", place("A", 1, 1))]))
    assert "B" in [loc["name"] for loc in weather_union(before, BOSTON)[0]]
    assert "B" not in [loc["name"] for loc in weather_union(after, BOSTON)[0]]


# --- default_key_of ---------------------------------------------------------------------------------------------------------


def test_the_default_key_is_the_default_place_when_fetched_else_the_first():
    paris = place("Paris", 48.85, 2.35)
    assert default_key_of([paris, BOSTON], BOSTON) == key_of(BOSTON)
    assert default_key_of([paris], BOSTON) == key_of(paris)
    assert default_key_of([], BOSTON) is None


# --- UnionState -------------------------------------------------------------------------------------------------------------


def test_a_new_union_state_is_empty_at_revision_zero():
    state = UnionState()
    assert state.revision("markets") == 0 and state.get("markets") == {"symbols": [], "capped": []}
    assert state.get("weather") == {"locations": [], "capped": [], "default": None}


def test_setting_a_different_value_bumps_only_that_widgets_revision():
    state = UnionState()
    assert state.set("markets", {"symbols": ["A"], "capped": []}) is True
    assert state.revision("markets") == 1 and state.revision("weather") == 0
    assert state.snapshot("markets") == (1, {"symbols": ["A"], "capped": []})


def test_setting_the_same_value_changes_nothing():
    state = UnionState()
    state.set("markets", {"symbols": ["A"], "capped": []})
    assert state.set("markets", {"symbols": ["A"], "capped": []}) is False
    assert state.revision("markets") == 1


def test_a_different_order_alone_is_not_a_change_but_the_new_order_is_kept():
    state = UnionState()
    state.set("markets", {"symbols": ["A", "B"], "capped": []})
    assert state.set("markets", {"symbols": ["B", "A"], "capped": []}) is False
    assert state.get("markets")["symbols"] == ["B", "A"] and state.revision("markets") == 1


def test_places_in_another_order_are_not_a_change_either():
    state = UnionState()
    paris, boston = place("Paris", 48.85, 2.35), dict(BOSTON)
    value = {"locations": [paris, boston], "capped": [], "default": key_of(boston)}
    state.set("weather", value)
    assert state.set("weather", {**value, "locations": [boston, paris]}) is False
    assert state.set("weather", {**value, "locations": [boston]}) is True


def test_a_changed_capped_list_is_a_change():
    state = UnionState()
    state.set("markets", {"symbols": ["A"], "capped": []})
    assert state.set("markets", {"symbols": ["A"], "capped": ["Z"]}) is True


def test_snapshots_and_gets_are_copies():
    state = UnionState()
    state.set("weather", {"locations": [dict(BOSTON)], "capped": ["k"], "default": "x"})
    state.get("weather")["locations"][0]["name"] = "changed"
    state.snapshot("weather")[1]["capped"].append("more")
    assert state.get("weather")["locations"][0]["name"] == "Boston, MA" and state.get("weather")["capped"] == ["k"]


def test_the_value_given_to_set_is_copied_too():
    state = UnionState()
    value = {"symbols": ["A"], "capped": []}
    state.set("markets", value)
    value["symbols"].append("B")
    assert state.get("markets")["symbols"] == ["A"]


def test_a_place_over_the_cap_on_two_cards_is_reported_once():
    places = [place(f"P{n}", 10.0 + n, 20.0 + n) for n in range(5)]
    cards = [weather(f"w{n}", p) for n, p in enumerate(places)] + [weather("again", places[4])]
    locations, capped = weather_union(doc(("a", cards)), BOSTON)
    assert len(locations) == 4 and capped == [key_of(places[4])]
