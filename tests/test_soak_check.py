"""tools/soak_check.py without the GCP source (wi-a fix round F3): its verdict needs neither /api/gcp-usage nor gcp
stream events, and it no longer hashes gcp-key.json. Only the pure summary is tested (the soak itself runs the real
server, which tests never do)."""

from types import SimpleNamespace

from tools import soak_check


def sample(t):
    return {"t": t, "wall": "12:00:00", "codes": {path: 200 for path in soak_check.ENDPOINTS}, "rss_mb": 80.0,
            "os_threads": 20, "server_cpu": 1.0, "py_threads": 10, "fetch_threads": 0, "fetch_peak": 1, "files": {},
            "tmp_files": [], "stream_subscribers": 1, "weather": {"age": 10, "stale": False},
            "system": {"age": 1, "stale": False}}


def stream(**events):
    return {"connected": True, "events": events, "last_version": {}, "pings": 1, "backwards": [], "max_gap": 2.0,
            "system_max_gap": 1.0,
            "ended_cleanly": True}


def summary(stream_info):
    samples = [sample(t) for t in range(0, 70, 10)]
    alive = {"alive": True}
    shutdown = {"seconds": 1.0, "exit_code": 0, "forced": False, "left_running": 0}
    return soak_check.build_summary(samples, 0, {}, {}, alive, alive, shutdown, "server log\n", 123,
                                    SimpleNamespace(duration=60, interval=10), stream_info)


def test_the_endpoints_and_watched_files_have_no_gcp():
    assert not [path for path in soak_check.ENDPOINTS if "gcp" in path]
    assert soak_check.WATCHED == ["deadlines.txt", "deadlines.txt.bak", "deadlines_archive.txt"]  # gcp-key.json is never hashed now; the .bak since wi-b


def test_the_verdict_passes_without_any_gcp_event_or_route():
    result = summary(stream(weather=3, finance=3, hn=2, news=2, system=60))
    assert result["verdict"]["stream_ok"] and result["verdict"]["all_200_after_first"]
    assert result["verdict"]["all_pass"]
    assert not [key for key in result if "gcp" in key] and not [key for key in result["verdict"] if "gcp" in key]
    text = soak_check.format_summary(result)
    assert "gcp" not in text.lower()


def test_a_missing_live_source_still_fails_the_stream_verdict():
    assert not summary(stream(weather=3, finance=3, hn=2, system=60))["verdict"]["stream_ok"]  # no news events
