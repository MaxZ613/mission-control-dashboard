"""Drives a fixed scenario through weather and finance and captures every byte a client can see:
the GET bodies, the health entries and the raw SSE chunks.

Used by tests/test_golden_bodies.py. The saved golden (tests/fixtures/golden_weather_finance.json) was recorded
from the step 6 code (git commit b9b99c3, before the registry refactor), by copying this file next to that
commit's server.py and calling `capture()` there. It uses only create_app's step 6 parameters, so it runs
against both versions. Never touches the network or the real deadline files.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx2

import server
from core.finance import TRACKED
from core.weather import WeatherUnavailable

T0 = datetime(2026, 11, 12, 22, 40, tzinfo=timezone.utc)
NO_DIR = Path(__file__).resolve().parent / "fixtures" / "no-such-dir"
WEATHER_OK = {"temperature": 47.9, "windspeed": 9.8, "condition_text": "PARTLY CLOUDY", "weathercode": 2,
              "source": "OPEN_METEO"}


def _finance(ok=None, errors=None):
    return {
        "tickers": {
            s: {"symbol": s, "name": TRACKED[s], "price": p, "prev_close": p - 1.0, "change": 1.0, "change_pct": 0.5,
                "history": [p - 1.0, p], "history_period": "1d", "session_high": p, "session_low": p - 1.0}
            for s, p in (ok or {}).items()
        },
        "errors": dict(errors or {}),
    }


class _Steps:
    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0

    def __call__(self):
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if isinstance(step, BaseException):
            raise step
        return step


class _Clock:
    now = T0

    def __call__(self):
        return self.now


def capture() -> dict:
    return asyncio.run(asyncio.wait_for(_capture(), 30))


async def _capture() -> dict:
    clock = _Clock()
    weather = _Steps(WEATHER_OK, {**WEATHER_OK, "temperature": 51.5}, WeatherUnavailable("METAR: HTTP 500; Open-Meteo: down"))
    finance = _Steps(
        _finance({"VOO": 600.0, "SCHD": 30.0}),
        _finance({"VOO": 601.5}, {"SCHD": "no data"}),
        _finance({}, {"VOO": "down", "SCHD": "down"}),
        RuntimeError("boom"),
    )
    app = server.create_app(weather_fetcher=weather, finance_fetcher=finance, clock=clock, start_refresher=False,
                            deadlines_path=NO_DIR / "d.txt", archive_path=NO_DIR / "a.txt")
    out = {"steps": [], "stream": []}
    async with app.router.lifespan_context(app):
        subscriber = app.state.hub.events()
        pending = asyncio.ensure_future(subscriber.__anext__())

        seen: dict[str, int] = {}

        async def drain():
            """Collect chunks until the stream has caught up with every cache version (polling, never an idle window)."""
            nonlocal pending
            cache = app.state.cache
            while True:
                caught_up = out["stream"] and all(seen.get(k, 0) == cache.version(k) for k in ("weather", "finance"))
                if caught_up:
                    return
                done, _ = await asyncio.wait({pending}, timeout=5)
                assert done, "the stream stalled"
                chunk = pending.result()
                out["stream"].append(chunk)
                match = re.match(r"event: (\w+)\nid: (\d+)", chunk)
                if match:
                    seen[match.group(1)] = int(match.group(2))
                pending = asyncio.ensure_future(subscriber.__anext__())

        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            async def snapshot(label):
                routes = {}
                for path in ("/api/weather", "/api/finance", "/api/finance/VOO", "/api/finance/SCHD"):
                    response = await client.get(path)
                    routes[path] = [response.status_code, json.loads(response.text)]
                health = (await client.get("/api/health")).json()["caches"]
                out["steps"].append({"label": label, "routes": routes,
                                     "health": {k: health[k] for k in ("weather", "finance")}})

            await drain()
            await snapshot("empty")
            for index in range(4):
                clock.now = T0 + timedelta(minutes=index + 1)
                await app.state.refresher.refresh_weather()
                await app.state.refresher.refresh_finance()
                await snapshot(f"round {index + 1}")
                await drain()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await subscriber.aclose()
    return out
