"""App factory for the real-process stream tests: `uvicorn stream_app:create --factory --app-dir tests`.

Fake fetchers, a short refresh interval and heartbeat, no network. STREAM_TEST_HANG=1 makes the
fetchers block forever (a hung source), STREAM_TEST_HANG_AFTER=<n> only after n successful calls. STREAM_TEST_BLOAT=<n> makes every finance
event carry n history points (big events, to fill a client's socket buffers quickly).
"""

import os
import threading
from pathlib import Path

from server import create_app

WEATHER = {"temperature": 12.5, "condition_text": "CLEAR", "source": "fake"}
NO_DEADLINES = Path(__file__).resolve().parent / "fixtures" / "no-such-dir"


def create():
    calls = {"n": 0}
    hang_after = int(os.environ.get("STREAM_TEST_HANG_AFTER", "-1" if not os.environ.get("STREAM_TEST_HANG") else "0"))
    never = threading.Event()

    def maybe_hang():
        calls["n"] += 1
        if 0 <= hang_after < calls["n"]:
            never.wait()  # daemon thread: a hung fetcher must not block process exit

    def weather():
        maybe_hang()
        return {**WEATHER, "temperature": 10.0 + calls["n"]}

    def finance():
        maybe_hang()
        price = 100.0 + calls["n"]
        history = [price] * int(os.environ.get("STREAM_TEST_BLOAT", "1"))
        return {"tickers": {"VOO": {"symbol": "VOO", "price": price, "history": history}}, "errors": {}}

    def hn():
        maybe_hang()
        return {"stories": [{"id": calls["n"], "rank": 1, "title": "Fake story", "score": calls["n"]}]}

    def news():
        maybe_hang()
        return {"headlines": [{"title": f"Fake headline {calls['n']}", "link": None, "published_at": None}], "source": "BBC_WORLD"}

    def system():
        maybe_hang()
        return {"cpu_pct": 1.0, "ram_pct": 2.0, "disk_pct": 3.0, "disk_path": "C:\\",
                "net": {"recv_bps": float(calls["n"]), "sent_bps": 0.0}, "disk_io": {"read_bps": 0.0, "write_bps": 0.0}}

    return create_app(
        weather_fetcher=weather,
        finance_fetcher=finance,
        hn_fetcher=hn,  # fakes for every source: this server must never reach the internet
        news_fetcher=news,
        system_fetcher=system,
        system_interval_s=float(os.environ.get("STREAM_TEST_INTERVAL", "0.3")),
        hn_interval_s=float(os.environ.get("STREAM_TEST_INTERVAL", "0.3")),
        news_interval_s=float(os.environ.get("STREAM_TEST_INTERVAL", "0.3")),
        refresh_interval_s=float(os.environ.get("STREAM_TEST_INTERVAL", "0.3")),
        fetch_timeout_s=float(os.environ.get("STREAM_TEST_TIMEOUT", "2")),
        stream_heartbeat_s=float(os.environ.get("STREAM_TEST_HEARTBEAT", "0.5")),
        deadlines_path=NO_DEADLINES / "deadlines.txt",
        pipeline_log_path=NO_DEADLINES / "pipeline.log",  # fake paths: this server never opens a real project file
        archive_path=NO_DEADLINES / "deadlines_archive.txt",
    )
