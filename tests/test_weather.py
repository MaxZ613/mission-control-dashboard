import ast
import json
import logging
import math
import sys
from pathlib import Path
from unittest import mock

import children
import pytest
from _needs import needs_v1
import requests
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core import weather as w

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

# The autouse network-guard fixture is function-scoped; it only patches sockets,
# so it is safe to reuse across hypothesis examples.
property_settings = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


class FakeResponse:
    def __init__(self, status_code=200, body=None, json_exc=None):
        self.status_code = status_code
        self._body = body
        self._json_exc = json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._body


def metar_ob(**overrides):
    ob = {"temp": 10.0, "wspd": 10, "wxString": "-RA", "cover": "OVC"}
    ob.update(overrides)
    return ob


def open_meteo_body(**overrides):
    cw = {
        "temperature": 47.94,
        "windspeed": 9.83,
        "weathercode": 2,
        "winddirection": 270,
        "time": "2026-11-12T12:00",
        "is_day": 1,
        "interval": 900,
    }
    cw.update(overrides)
    return {"current_weather": cw}


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def fake_get(monkeypatch):
    """Patch requests.get; route by URL. Configure via .metar / .open_meteo (response or exception)."""

    class Router:
        def __init__(self):
            self.metar = FakeResponse(200, [metar_ob()])
            self.open_meteo = FakeResponse(200, open_meteo_body())
            self.calls = []  # (url, timeout)

        def __call__(self, url, timeout=None, **kwargs):
            self.calls.append((url, timeout))
            if url == w.METAR_URL:
                result = self.metar
            elif url == w.OPEN_METEO_URL:
                result = self.open_meteo
            else:
                raise AssertionError(f"unexpected URL requested: {url}")
            if isinstance(result, Exception):
                raise result
            return result

        def urls(self):
            return [u for u, _ in self.calls]

    router = Router()
    monkeypatch.setattr(w.requests, "get", router)
    return router


# --- decode_metar_condition ---------------------------------------------------

@pytest.mark.parametrize(
    "wx, cover, expected",
    [
        ("TSRA", "", "⚡ THUNDERSTORM"),
        ("TSGR", "", "⛈️ THUNDERSTORM W/ HAIL"),
        ("+RA", "", "🌧️ HEAVY RAIN"),
        ("-RA BR", "", "🌦️ LIGHT RAIN"),
        ("RA", "", "🌧️ RAIN"),
        ("+DZ", "", "🌧️ DENSE DRIZZLE"),
        ("-DZ", "", "🌦️ DRIZZLE"),
        ("+SN", "", "❄️ HEAVY SNOW"),
        ("-SN", "", "🌨️ LIGHT SNOW"),
        ("SN", "", "🌨️ SNOW"),
        ("FG", "", "🌫️ FOG"),
        ("HZ", "", "🌫️ MIST"),
        ("", "CLR", "☀️ CLEAR SKY"),
        ("", "SKC", "☀️ CLEAR SKY"),
        ("", "FEW", "🌤️ MAINLY CLEAR"),
        ("", "SCT", "⛅ PARTLY CLOUDY"),
        ("", "BKN", "⛅ MOSTLY CLOUDY"),
        ("", "OVC", "☁️ OVERCAST"),
        (None, None, "☁️ OVERCAST"),
        ("-ra", "ovc", "🌦️ LIGHT RAIN"),
    ],
)
def test_decode_metar_condition(wx, cover, expected):
    assert w.decode_metar_condition(wx, cover) == expected


# --- T4: differential test against V1 -----------------------------------------
# Removed when V1 (main.py) is retired, same as the WMO drift guard below.

DIFF_WX = [
    "", "TS", "TSRA", "TSGR", "+TSRA", "+RA", "-RA", "RA", "HVY RA", "LT RA", "SHRA", "FZRA",
    "-RA BR", "+DZ", "-DZ", "DZ", "+SN", "-SN", "SN", "RASN", "BLSN", "FG", "BCFG", "BR", "HZ",
    "VCSH", "UP", "-ra", None,
]
DIFF_COVER = ["", "CLR", "SKC", "FEW", "SCT", "BKN", "OVC", "OVX", "VV", "ovc", None]


def _load_v1_decoder():
    """Pull _decode_metar_condition out of main.py with ast; main.py is never imported."""
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_decode_metar_condition":
            module = ast.Module(body=[node], type_ignores=[])
            namespace = {}
            exec(compile(module, "main.py", "exec"), namespace)
            return namespace["_decode_metar_condition"]
    raise AssertionError("_decode_metar_condition not found in main.py")


@needs_v1
def test_decoder_matches_v1_on_full_grid():
    v1 = _load_v1_decoder()
    mismatches = [
        (wx, cover, v1(None, wx, cover), w.decode_metar_condition(wx, cover))
        for wx in DIFF_WX
        for cover in DIFF_COVER
        if v1(None, wx, cover) != w.decode_metar_condition(wx, cover)
    ]
    assert len(DIFF_WX) * len(DIFF_COVER) >= 300
    assert mismatches == []


# --- wmo_condition ------------------------------------------------------------

@pytest.mark.parametrize("code, text", [(0, "☀️ CLEAR SKY"), (42, "CONDITION CODE 42"), (None, "CONDITION UNKNOWN")])
def test_wmo_condition(code, text):
    assert w.wmo_condition(code) == text


@needs_v1
def test_wmo_table_matches_v1_module():
    """Guard against drift: parse V1's table with ast (no import of customtkinter).

    Removed when V1 is retired.
    """
    tree = ast.parse((ROOT / "modules" / "weather_module.py").read_text(encoding="utf-8"))
    v1 = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "WMO_WEATHER_CODES" for t in node.targets
        ):
            v1 = ast.literal_eval(node.value)
    assert v1 == w.WMO_WEATHER_CODES


# --- fetch_metar --------------------------------------------------------------

def test_metar_happy_path(fake_get):
    result = w.fetch_metar()
    assert result == {"temperature": 50.0, "windspeed": 11.5, "condition_text": "🌦️ LIGHT RAIN",
                      "weathercode": None, "source": "KBOS_METAR"}
    assert fake_get.calls == [(w.METAR_URL, 5)]


MISSING = object()


@pytest.mark.parametrize(
    "field, value, key, expected",
    [
        ("temp", -3.3, "temperature", 26.1),  # rounded to one decimal
        ("temp", 0, "temperature", 32.0),  # zero is a valid temperature
        ("temp", "10", "temperature", 50.0),  # pinned: numeric strings are coerced, as V1's float math would
        ("wspd", None, "windspeed", 0.0),
        ("wspd", MISSING, "windspeed", 0.0),
        ("wspd", "VRB", "windspeed", 0.0),
        ("wspd", float("nan"), "windspeed", 0.0),
        ("wspd", float("inf"), "windspeed", 0.0),
        ("wspd", True, "windspeed", 0.0),
        ("wspd", [5], "windspeed", 0.0),
        ("wspd", {"kt": 5}, "windspeed", 0.0),
        ("wspd", 1.7e308, "windspeed", 0.0),  # overflows after conversion
        ("wspd", 100, "windspeed", 115.1),  # 100 kt * 1.15078: pins the constant (1.15 would give 115.0)
        ("wspd", 16, "windspeed", 18.4),  # the real fixture's value, hand computed: 16 * 1.15078 = 18.41
    ],
)
def test_metar_value_edge_cases(fake_get, field, value, key, expected):
    ob = metar_ob()
    if value is MISSING:
        del ob[field]
    else:
        ob[field] = value
    fake_get.metar = FakeResponse(200, [ob])
    assert w.fetch_metar()[key] == expected


METAR_NAN_FROM_JSON = json.loads('[{"temp": NaN, "wspd": 5, "wxString": "", "cover": "CLR"}]')  # what a real response could hold


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(500, []),
        requests.ConnectionError("down"),
        requests.Timeout("slow"),
        FakeResponse(200, json_exc=ValueError("bad json")),
        FakeResponse(200, []),
        FakeResponse(200, {}),
        FakeResponse(200, None),
        FakeResponse(200, ["not an object"]),
        FakeResponse(200, [None]),
        FakeResponse(200, [metar_ob(temp=None)]),
        FakeResponse(200, [{"wspd": 5}]),
        FakeResponse(200, [metar_ob(temp="warm")]),
        FakeResponse(200, [metar_ob(temp=float("nan"))]),
        FakeResponse(200, METAR_NAN_FROM_JSON),
        FakeResponse(200, [metar_ob(temp=float("inf"))]),
        FakeResponse(200, [metar_ob(temp=float("-inf"))]),
        FakeResponse(200, [metar_ob(temp=True)]),
        FakeResponse(200, [metar_ob(temp=[10])]),
        FakeResponse(200, [metar_ob(temp=1e308)]),
    ],
    ids=[
        "status500", "connection_error", "timeout", "invalid_json", "empty_list", "not_a_list", "null_body",
        "observation_is_string", "observation_is_null", "temp_none", "temp_missing", "temp_non_numeric", "temp_nan",
        "temp_nan_from_json", "temp_inf", "temp_neg_inf", "temp_bool", "temp_list", "temp_overflows_after_conversion",
    ],
)
def test_metar_failures_return_none(fake_get, response):
    fake_get.metar = response
    assert w.fetch_metar() is None


@pytest.mark.parametrize("field", ["wxString", "cover"])
@pytest.mark.parametrize("value", [5, [1], {"a": 1}, True], ids=["int", "list", "dict", "bool"])
def test_metar_non_string_wx_or_cover_is_ignored(fake_get, field, value):
    ob = metar_ob(wxString="", cover="")
    ob[field] = value
    fake_get.metar = FakeResponse(200, [ob])
    result = w.fetch_metar()
    assert result is not None
    assert result["condition_text"] == "☁️ OVERCAST"


# --- fetch_open_meteo ---------------------------------------------------------

def test_open_meteo_happy_path(fake_get):
    result = w.fetch_open_meteo()
    assert result == {"temperature": 47.9, "windspeed": 9.8, "condition_text": "⛅ PARTLY CLOUDY",
                      "weathercode": 2, "source": "OPEN_METEO"}
    assert fake_get.calls == [(w.OPEN_METEO_URL, 8)]


OPEN_METEO_NAN_FROM_JSON = json.loads('{"current_weather": {"temperature": NaN}}')


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(503, {}),
        requests.Timeout("slow"),
        FakeResponse(200, json_exc=ValueError("bad json")),
        FakeResponse(200, {}),
        FakeResponse(200, []),
        FakeResponse(200, None),
        FakeResponse(200, {"current_weather": {}}),
        FakeResponse(200, {"current_weather": "oops"}),
        FakeResponse(200, {"current_weather": {"windspeed": 5.0, "weathercode": 1}}),
        FakeResponse(200, open_meteo_body(temperature=None)),
        FakeResponse(200, open_meteo_body(temperature="hot")),
        FakeResponse(200, open_meteo_body(temperature=float("nan"))),
        FakeResponse(200, OPEN_METEO_NAN_FROM_JSON),
        FakeResponse(200, open_meteo_body(temperature=float("inf"))),
        FakeResponse(200, open_meteo_body(temperature=float("-inf"))),
        FakeResponse(200, open_meteo_body(temperature=True)),
    ],
    ids=[
        "status503", "timeout", "invalid_json", "empty_body", "list_body", "null_body", "empty_current_weather",
        "current_weather_not_object", "temperature_missing", "temperature_none", "temperature_non_numeric",
        "temperature_nan", "temperature_nan_from_json", "temperature_inf", "temperature_neg_inf", "temperature_bool",
    ],
)
def test_open_meteo_failures_return_none(fake_get, response):
    fake_get.open_meteo = response
    assert w.fetch_open_meteo() is None


BAD_CODES = ["storm", "2", 2.7, True, False, float("nan"), float("inf"), [2], {"c": 2}]
UNKNOWN = {"weathercode": None, "condition_text": "CONDITION UNKNOWN"}


@pytest.mark.parametrize(
    "body, expected",
    [
        ({"current_weather": {"temperature": 40.0}}, {"windspeed": 0.0, **UNKNOWN}),  # optional fields missing
        *[(open_meteo_body(windspeed=v), {"temperature": 47.9, "windspeed": 0.0})
          for v in ["fast", float("nan"), float("inf"), True, [3], None]],  # unusable wind speed becomes 0.0
        (open_meteo_body(weathercode=2.0), {"weathercode": 2, "condition_text": "⛅ PARTLY CLOUDY"}),
        (open_meteo_body(weathercode=42), {"weathercode": 42, "condition_text": "CONDITION CODE 42"}),
        *[(open_meteo_body(weathercode=c), {"temperature": 47.9, "windspeed": 9.8, **UNKNOWN}) for c in BAD_CODES],
    ],
    ids=["optional-fields-missing", *[f"wind-{i}" for i in range(6)], "integer-valued-float-code", "unknown-integer-code",
         *[f"bad-code-{i}" for i in range(len(BAD_CODES))]],
)
def test_open_meteo_value_edge_cases_keep_the_reading(fake_get, body, expected):
    fake_get.open_meteo = FakeResponse(200, body)
    result = w.fetch_open_meteo()
    assert result is not None and {k: result[k] for k in expected} == expected
    if expected.get("weathercode") is not None:
        assert type(result["weathercode"]) is int


# --- get_weather --------------------------------------------------------------

@pytest.mark.parametrize(
    "metar, open_meteo, source, urls",
    [
        (None, None, "KBOS_METAR", [w.METAR_URL]),  # METAR is fine: Open-Meteo is never asked
        (FakeResponse(500, []), None, "OPEN_METEO", [w.METAR_URL, w.OPEN_METEO_URL]),
        (FakeResponse(200, [metar_ob(temp=None)]), None, "OPEN_METEO", None),
        (FakeResponse(200, [metar_ob(temp=float("nan"))]), None, "OPEN_METEO", None),
        # with METAR down, a bad weathercode must not turn into WeatherUnavailable
        (FakeResponse(500, []), FakeResponse(200, open_meteo_body(weathercode="storm")), "OPEN_METEO", None),
    ],
    ids=["metar-ok", "metar-http-error", "metar-null-temp", "metar-nan-temp", "bad-weathercode-keeps-the-reading"],
)
def test_get_weather_prefers_metar_and_falls_back_to_open_meteo(fake_get, metar, open_meteo, source, urls):
    if metar is not None:
        fake_get.metar = metar
    if open_meteo is not None:
        fake_get.open_meteo = open_meteo
    result = w.get_weather()
    assert result["source"] == source
    if urls is not None:
        assert fake_get.urls() == urls
    if open_meteo is not None:
        assert result["weathercode"] is None


@pytest.mark.parametrize(
    "metar, open_meteo, expected",
    [
        (FakeResponse(500, []), requests.ConnectionError("down"),
         "METAR: HTTP 500; Open-Meteo: request failed: ConnectionError"),
        (requests.Timeout("slow"), FakeResponse(503, {}), "METAR: request failed: Timeout; Open-Meteo: HTTP 503"),
        (FakeResponse(200, json_exc=ValueError("x")), FakeResponse(200, json_exc=ValueError("x")),
         "METAR: invalid JSON; Open-Meteo: invalid JSON"),
        (FakeResponse(200, []), FakeResponse(200, {"current_weather": {}}),
         "METAR: unexpected body (not a non-empty list); Open-Meteo: no current_weather"),
        (FakeResponse(200, [metar_ob(temp=None)]), FakeResponse(200, open_meteo_body(temperature=None)),
         "METAR: no temperature; Open-Meteo: no temperature"),
        (FakeResponse(200, [metar_ob(temp=float("nan"))]), FakeResponse(200, open_meteo_body(temperature="hot")),
         "METAR: temperature is not a finite number; Open-Meteo: temperature is not a finite number"),
        (FakeResponse(200, ["x"]), FakeResponse(200, []),
         "METAR: first observation is not an object; Open-Meteo: unexpected body (not an object)"),
    ],
    ids=["http_and_connection", "timeout_and_http", "invalid_json", "empty_bodies", "no_temp", "non_finite", "wrong_types"],
)
def test_weather_unavailable_message_explains_each_source(fake_get, metar, open_meteo, expected):
    fake_get.metar = metar
    fake_get.open_meteo = open_meteo
    with pytest.raises(w.WeatherUnavailable) as excinfo:
        w.get_weather()
    assert str(excinfo.value) == expected


# --- logging: a WARNING from core.weather on every failure path (level and logger only) ----------------------

LOGGED = [
    ("metar", FakeResponse(500, [])),
    ("metar", requests.ConnectionError("down")),
    ("metar", FakeResponse(200, json_exc=ValueError("bad json"))),
    ("metar", FakeResponse(200, [])),
    ("metar", FakeResponse(200, None)),
    ("metar", FakeResponse(200, ["x"])),
    ("metar", FakeResponse(200, [metar_ob(temp=None)])),
    ("metar", FakeResponse(200, [metar_ob(temp="warm")])),
    ("metar", FakeResponse(200, [metar_ob(temp=float("nan"))])),
    ("metar", FakeResponse(200, [metar_ob(temp=1e308)])),
    ("open_meteo", FakeResponse(503, {})),
    ("open_meteo", requests.Timeout("slow")),
    ("open_meteo", FakeResponse(200, json_exc=ValueError("bad json"))),
    ("open_meteo", FakeResponse(200, {"current_weather": {}})),
    ("open_meteo", FakeResponse(200, open_meteo_body(temperature=None))),
    ("open_meteo", FakeResponse(200, open_meteo_body(temperature=float("nan")))),
    ("open_meteo", FakeResponse(200, open_meteo_body(weathercode="storm"))),  # the reading is kept, the code is not
]


@pytest.mark.parametrize("which, response", LOGGED, ids=range(len(LOGGED)))
def test_failures_log_a_warning_from_core_weather(fake_get, caplog, which, response):
    setattr(fake_get, which, response)
    with caplog.at_level(logging.WARNING, logger="core.weather"):
        (w.fetch_metar if which == "metar" else w.fetch_open_meteo)()
    assert any(r.name == "core.weather" and r.levelno == logging.WARNING for r in caplog.records)


def test_success_logs_no_warning(fake_get, caplog):
    with caplog.at_level(logging.WARNING, logger="core.weather"):
        w.fetch_metar()
        w.fetch_open_meteo()
    assert not [r for r in caplog.records if r.name == "core.weather" and r.levelno == logging.WARNING]


# --- T5: contract tests on real saved responses -------------------------------

def test_metar_contract_fixture_has_expected_real_shape():
    body = load_fixture("metar_kbos.json")
    assert isinstance(body, list) and len(body) == 1
    ob = body[0]
    assert ob["icaoId"] == "KBOS"
    assert isinstance(ob["temp"], (int, float)) and not isinstance(ob["temp"], bool)
    assert isinstance(ob["wspd"], (int, float))
    assert isinstance(ob["wxString"], str) and isinstance(ob["cover"], str)


def test_metar_contract_fixture_through_real_fetcher(fake_get):
    fake_get.metar = FakeResponse(200, load_fixture("metar_kbos.json"))
    # Fixture: temp 8.3 C, wspd 16 kt, wxString "-RA", cover "OVC"
    assert w.fetch_metar() == {
        "temperature": 46.9,
        "windspeed": 18.4,
        "condition_text": "🌦️ LIGHT RAIN",
        "weathercode": None,
        "source": "KBOS_METAR",
    }


def test_open_meteo_contract_fixture_has_expected_real_shape():
    cw = load_fixture("open_meteo.json")["current_weather"]
    assert isinstance(cw["temperature"], (int, float))
    assert isinstance(cw["windspeed"], (int, float))
    assert isinstance(cw["weathercode"], int) and not isinstance(cw["weathercode"], bool)


def test_open_meteo_contract_fixture_through_real_fetcher(fake_get):
    fake_get.open_meteo = FakeResponse(200, load_fixture("open_meteo.json"))
    # Fixture: 46.8 F, 11.6 mph, weathercode 61
    assert w.fetch_open_meteo() == {
        "temperature": 46.8,
        "windspeed": 11.6,
        "condition_text": "🌧️ SLIGHT RAIN",
        "weathercode": 61,
        "source": "OPEN_METEO",
    }


# --- T6: property tests -------------------------------------------------------

DECODER_LABELS = {
    "⛈️ THUNDERSTORM W/ HAIL", "⚡ THUNDERSTORM", "🌧️ HEAVY RAIN", "🌦️ LIGHT RAIN", "🌧️ RAIN",
    "🌧️ DENSE DRIZZLE", "🌦️ DRIZZLE", "❄️ HEAVY SNOW", "🌨️ LIGHT SNOW", "🌨️ SNOW", "🌫️ FOG",
    "🌫️ MIST", "☀️ CLEAR SKY", "🌤️ MAINLY CLEAR", "⛅ PARTLY CLOUDY", "⛅ MOSTLY CLOUDY",
    "☁️ OVERCAST",
}

json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(),
)
json_values = st.recursive(
    json_scalars,
    lambda children: st.one_of(st.lists(children, max_size=4), st.dictionaries(st.text(max_size=8), children, max_size=4)),
    max_leaves=10,
)
# Field-level values: biased towards numbers and the odd types that have caused trouble.
field_values = st.one_of(json_scalars, json_values)

metar_shaped = st.lists(
    st.fixed_dictionaries(
        {"temp": field_values, "wspd": field_values, "wxString": field_values, "cover": field_values}
    ),
    min_size=1,
    max_size=2,
)
open_meteo_shaped = st.fixed_dictionaries(
    {
        "current_weather": st.fixed_dictionaries(
            {"temperature": field_values, "windspeed": field_values, "weathercode": field_values}
        )
    }
)


def _assert_valid_payload_or_none(result, source):
    if result is None:
        return
    assert set(result) == {"temperature", "windspeed", "condition_text", "weathercode", "source"}
    assert isinstance(result["temperature"], float) and math.isfinite(result["temperature"])
    assert isinstance(result["windspeed"], float) and math.isfinite(result["windspeed"])
    assert isinstance(result["condition_text"], str) and result["condition_text"]
    assert result["weathercode"] is None or (
        isinstance(result["weathercode"], int) and not isinstance(result["weathercode"], bool)
    )
    assert result["source"] == source


@property_settings
@given(wx=st.one_of(st.none(), st.text()), cover=st.one_of(st.none(), st.text()))
def test_property_decoder_never_raises_and_returns_known_label(wx, cover):
    assert w.decode_metar_condition(wx, cover) in DECODER_LABELS


@property_settings
@given(body=st.one_of(json_values, metar_shaped))
def test_property_fetch_metar_never_raises(body):
    with mock.patch.object(w.requests, "get", return_value=FakeResponse(200, body)):
        _assert_valid_payload_or_none(w.fetch_metar(), "KBOS_METAR")


@property_settings
@given(body=st.one_of(json_values, open_meteo_shaped))
def test_property_fetch_open_meteo_never_raises(body):
    with mock.patch.object(w.requests, "get", return_value=FakeResponse(200, body)):
        _assert_valid_payload_or_none(w.fetch_open_meteo(), "OPEN_METEO")


# --- T3: the network guard itself ---------------------------------------------

def test_network_guard_blocks_real_requests():
    with pytest.raises(RuntimeError, match="network access in tests"):
        requests.get("http://example.invalid", timeout=1)


def test_network_guard_blocks_raw_socket_connect():
    import socket

    sock = socket.socket()
    try:
        with pytest.raises(RuntimeError, match="network access in tests"):
            sock.connect(("93.184.216.34", 9))
        with pytest.raises(RuntimeError, match="network access in tests"):
            sock.connect_ex(("93.184.216.34", 9))
    finally:
        sock.close()


# --- isolation ----------------------------------------------------------------

def test_core_weather_does_not_import_customtkinter():
    code = (
        "import core.weather, sys; "
        "assert 'customtkinter' not in sys.modules; "
        "assert 'fastapi' not in sys.modules; "
        "assert not any(m == 'modules' or m.startswith('modules.') for m in sys.modules)"
    )
    result = children.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
