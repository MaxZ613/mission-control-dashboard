"""Step 7 part A: weather and finance bodies, health entries and stream chunks. Byte-for-byte what they were before the registry
refactor, except for the keys stage 2 G5 added (finance `capped`; weather `locations`, `default`, `errors`, `capped`): the golden was
re-recorded after checking that no existing key changed its value (the stage 1 shape stays readable at the top level)."""

import json
from pathlib import Path

import golden_bodies

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "golden_weather_finance.json"


def test_weather_and_finance_bodies_health_entries_and_stream_chunks_match_the_saved_step_6_output():
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    actual = json.loads(json.dumps(golden_bodies.capture()))  # as JSON: tuples become lists, as in the golden
    assert actual["steps"] == expected["steps"]
    assert actual["stream"] == expected["stream"]  # the raw SSE text, chunk by chunk
