r"""A deterministic demo backend for developing and testing the frontend. No network, no real file, no credentials.

Run (from the repo root, with the project's interpreter):

    .venv\Scripts\python.exe tools\demo_server.py [--exit-on-stdin-eof]

It is the real app (`server.create_app`) with fake fetchers for all five sources (weather and finance honour the widget settings:
any symbol gets a deterministic fake price, any place in `PLACES` a fake METAR station; the geocoder and the symbol lookup
are fakes too: "ZZ..." symbols do not exist; the settings file is in the temp directory), so every route, the stream, the error
shape, the Host / Origin checks and the CORS headers behave exactly as in production; only the data is invented. Values
vary gently and deterministically with the time since start (sine waves), so a UI visibly updates.

Environment:
    DASHBOARD_PORT         port on 127.0.0.1 (default 8100; the real server's default is 8000)
    DASHBOARD_DEV_ORIGINS  comma-separated dev-server origins to allow, e.g. http://localhost:5173 (as for server.py)
    DEMO_SCENARIO          which panel state to show (default ok):
        ok           every source succeeds on every fetch
        stale        every source succeeds once, then fails: data kept, `stale: true` with an `error`
        unavailable  every source fails from the start: the cached routes answer 503 in the one error shape
        error        every source alternates success and failure
        slow         every fetch takes 3 seconds (loading skeletons)
        leak-stale        like stale, but only finance fails, and its error names a tracked symbol ("VOO: last_price
                          invalid", as the real backend words it): a privacy test for the Stale pill
        leak-unavailable  finance fails from the start with that error: a privacy test for the unavailable reason
    DEMO_LIVE_LOG          set to 1 (`pnpm demo` does) to append a pipeline-log line every 15 s, so the log visibly grows

Intervals: system 1 s, weather / finance / Hacker News 5 s, news 30 s. At start it makes a temp directory
(removed at exit) with a deadlines file (one task in each state, times relative to now, one invalid range), an archive file
and a pipeline log of about 30 lines, and passes those paths to the app. The real deadlines.txt, deadlines_archive.txt,
pipeline.log and the GCP key file (its source was removed in W0) are never opened. The projects list
(P0) is two small git repos made in the same temp directory at start (`DemoProjects`), each with a fixture
test-run record for the Build and test health card (wi-d, `write_demo_test_records`).

`PRIVATE_STRINGS` lists the sample values a privacy mask must hide (deadline names, log words, the demo repos' names,
the finance symbols' names); `PRIVATE_SYMBOLS` the tickers; `SEMIPRIVATE_ALIASES` the deadline aliases.
"""

import itertools
import json
import math
import zlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # run as `python tools\demo_server.py`: the repo root is not on the path yet
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from tools import demo_agents  # noqa: E402
from tools import demo_loops  # noqa: E402
from tools import demo_timeline  # noqa: E402
from core import atomic_write, git_status  # noqa: E402
from core.errors import SourceUnavailable  # noqa: E402
from core.deadlines import COMPLETED_FLAGS  # noqa: E402
from core.finance import TRACKED, TickerUnavailable  # noqa: E402

DEFAULT_DEMO_PORT = 8100
SCENARIOS = ("ok", "stale", "unavailable", "error", "slow", "leak-stale", "leak-unavailable")
LEAK_ERROR = f"{next(iter(TRACKED))}: last_price invalid"  # how core/finance words a bad symbol: it names the ticker
SLOW_S = 3.0
INTERVALS = {"refresh_interval_s": 5.0, "hn_interval_s": 5.0, "news_interval_s": 30.0, "system_interval_s": 1.0}

DEADLINE_NAMES = ("Demo Secret Task Alpha", "Demo Secret Task Bravo", "Demo Secret Task Charlie", "Demo Secret Task Delta",
                  "Demo Secret Task Echo", "Demo Secret Task Foxtrot", "Demo Secret Task Golf")
ARCHIVED_NAMES = ("Demo Secret Archived Hotel", "Demo Secret Archived India")
SEMIPRIVATE_ALIASES = ("DemoAlias-A", "DemoAlias-B", "DemoAlias-C", "DemoAlias-D", "DemoAlias-E", "DemoAlias-F", "DemoAlias-G")
LOG_WORDS = ("Confidential-Merger-Memo", "Private-Salary-Review", "Secret-Launch-Codename")
PRIVATE_SYMBOLS = tuple(TRACKED)
DEMO_PLACES = ("Boston, MA",)  # the default weather location's name: masked from semi up (the Weather card's label)
PLACES = (  # the fake geocoder's whole world: (name, admin1, country, latitude, longitude, METAR station or None)
    ("Boston", "Massachusetts", "United States", 42.3584, -71.0598, "KBOS"),
    ("Paris", "Ile-de-France", "France", 48.8534, 2.3488, "LFPG"),
    ("Parisville", "Quebec", "Canada", 46.2, -71.8, None),
    ("London", "England", "United Kingdom", 51.5085, -0.1257, "EGLL"),
    ("Tokyo", "Tokyo", "Japan", 35.6895, 139.6917, "RJTT"),
    ("Springfield", "Illinois", "United States", 39.7817, -89.6501, "KSPI"),
    ("Springfield", "Massachusetts", "United States", 42.1015, -72.5898, None),
    ("Reykjavik", "Capital Region", "Iceland", 64.1355, -21.8954, "BIKF"),
)
DEMO_STEP_NAMES = ("Demo Secret Step Kilo", "demo-b-secret-redesign")  # wi-e: `names` data, masked from semi up
DEMO_HIDDEN_BRIEF = "demo-k-secret-kilo"  # wi-e: a brief stem the stage progress answer never serves (regression guard)
NEVER_SERVED = (DEMO_HIDDEN_BRIEF,)  # private strings that must not be in any answer, even at privacy off
PRIVATE_STRINGS = (*DEADLINE_NAMES, *ARCHIVED_NAMES, *LOG_WORDS, *TRACKED.values(), *DEMO_PLACES,
                   *demo_agents.DEMO_PRIVATE,  # A3: the agents' project labels
                   "Mission Control (demo)", "Website (demo)",  # P0: the demo repos' names (DEMO_REPOS)
                   *DEMO_STEP_NAMES, *NEVER_SERVED,  # wi-e: the stage progress step names
                   "feature/demo-widgets", "redesign/landing-page",  # wi-c: their branches (DEMO_REPOS)
                   "Demo Secret PR Widget Polish", "Demo Secret PR Draft Layout")  # wi-c: the fake gh's PR titles

_BASE_PRICE = {"VOO": 612.34, "SCHD": 28.76}


def _wave(t: float, period: float, phase: float = 0.0) -> float:
    return math.sin(2 * math.pi * t / period + phase)


def _iso_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- fake fetchers: exactly the shape of each real fetcher's return value (the cache adds fetched_at / stale / error) ---------


def demo_price(symbol: str) -> float:
    """A stable fake base price for any symbol (not Python's hash(), which changes per process)."""
    return _BASE_PRICE.get(symbol) or round(20.0 + zlib.crc32(symbol.encode()) % 48000 / 100.0, 2)


def symbol_exists(symbol: str) -> bool:
    """The demo's symbol lookup: every valid symbol exists except those starting with ZZ (the e2e tests' "unknown symbol")."""
    return not symbol.startswith("ZZ")


def demo_ticker_fetcher(symbol: str) -> dict:
    """Stands in for core.finance.fetch_ticker in the symbol route: a flat, deterministic payload, or TickerUnavailable."""
    if not symbol_exists(symbol):
        raise TickerUnavailable("no data")
    price = demo_price(symbol)
    return {"symbol": symbol, "name": TRACKED.get(symbol, f"{symbol} DEMO CO"), "price": price, "prev_close": price, "change": 0.0, "change_pct": 0.0,
            "history": [price, price], "history_times": [0, 300], "history_period": "1d", "session_high": price, "session_low": price}


def demo_geocoder(query: str) -> list[dict]:
    """A fake place search: the places whose name contains the query (case-insensitive), at most 8."""
    needle = query.strip().casefold()
    return [{"name": name, "admin1": admin1, "country": country, "latitude": lat, "longitude": lon}
            for name, admin1, country, lat, lon, _ in PLACES if needle in name.casefold()][:8]


def demo_station_finder(latitude: float, longitude: float) -> str | None:
    """A fake nearest-station lookup: the station of the place within 0.2 degrees, if it has one."""
    for _, _, _, lat, lon, station in PLACES:
        if abs(lat - latitude) < 0.2 and abs(lon - longitude) < 0.2:
            return station
    return None


def make_fetchers(elapsed=None, now=None) -> dict:
    """{source: fetcher}. `elapsed()` is the seconds since start and `now()` the current time (injected by the tests)."""
    started = time.monotonic()
    elapsed = elapsed or (lambda: time.monotonic() - started)
    now = now or (lambda: datetime.now(timezone.utc))
    weather_polls = itertools.count()
    hn_polls = itertools.count()

    def weather(settings=None) -> dict:
        n = next(weather_polls)
        step = abs(n % 20 - 10)  # a triangle wave: the temperature moves a tenth of a degree per poll
        location = (settings or {}).get("location") or {"name": DEMO_PLACES[0], "latitude": 42.37, "longitude": -71.11, "station": "KBOS"}
        offset = round(location["latitude"] / 3.0 % 20.0, 1)  # another place, another (fixed) temperature
        station = location.get("station")
        return {"temperature": round(40.0 + offset + 0.1 * step, 1), "windspeed": round(9.0 + 0.1 * step, 1),
                "condition_text": "PARTLY CLOUDY", "weathercode": None, "source": f"{station}_METAR" if station else "OPEN_METEO",
                "location_name": location["name"]}

    def finance(settings=None) -> dict:
        t = elapsed()
        tickers = {}
        symbols = (settings or {}).get("symbols") or list(TRACKED)
        for index, symbol in enumerate(symbols):
            name = TRACKED.get(symbol, f"{symbol} DEMO CO")
            base = demo_price(symbol)

            def price(at: float, base=base, index=index) -> float:
                return round(base * (1 + 0.008 * _wave(at, 240.0, index)), 2)  # within +-0.8% of the base

            current = price(t)

            def smooth(at: float, base=base, index=index, current=current) -> float:
                # The history is a gentle curve (a two-hour wave, within +-0.4%) that ends exactly at the current price: the
                # 5-minute points of the live wave above would alias into noise.
                drift = base * 0.004 * (_wave(at, 7200.0, index) - _wave(t, 7200.0, index))
                return round(current + drift, 2)

            history = [smooth(t - (29 - k) * 300.0) for k in range(30)]  # 5-minute points, oldest first
            history_times = [int(now().timestamp()) - (29 - k) * 300 for k in range(30)]  # epoch seconds, 5 minutes apart, ending now
            prev_close = round(base * 0.998, 2)
            tickers[symbol] = {"symbol": symbol, "name": name, "price": current, "prev_close": prev_close,
                               "change": round(current - prev_close, 2), "change_pct": round((current - prev_close) / prev_close * 100, 2),
                               "history": history, "history_times": history_times, "history_period": "1d", "session_high": max(history), "session_low": min(history)}
        return {"tickers": tickers, "errors": {}}

    def hn() -> dict:
        n = next(hn_polls)
        moment = now()
        stories = []
        for rank in range(1, 6):
            story_id = 40_000_000 + rank
            stories.append({"id": story_id, "rank": rank, "title": f"Demo story {rank}: a deterministic headline", "score": 120 - rank * 11 + n,
                            "domain": "example.com", "comments": 40 - rank * 5 + n // 2, "posted_at": _iso_z(moment - timedelta(minutes=rank * 47)),
                            "by": f"demo_user_{rank}", "description": f"A short deterministic description of demo story {rank}.",
                            "url": f"https://example.com/story/{rank}", "hn_url": f"https://news.ycombinator.com/item?id={story_id}"})
        return {"stories": stories}

    def news() -> dict:
        moment = now()
        return {"headlines": [{"title": f"Demo headline {n}: something deterministic happened in the world",
                               "link": f"https://example.com/news/{n}", "published_at": _iso_z(moment - timedelta(minutes=n * 23))}
                              for n in range(1, 16)], "source": "BBC_WORLD"}

    def system() -> dict:
        t = elapsed()
        return {"cpu_pct": round(30.0 + 15.0 * _wave(t, 40.0), 1), "ram_pct": round(70.0 + 1.5 * _wave(t, 90.0, 1.0), 1),
                "disk_pct": 88.0, "disk_path": "C:\\",
                "net": {"recv_bps": round(1_200_000 + 1_000_000 * _wave(t, 20.0)), "sent_bps": round(150_000 + 100_000 * _wave(t, 13.0, 2.0))},
                "disk_io": {"read_bps": round(400_000 + 350_000 * _wave(t, 17.0, 1.0)), "write_bps": round(900_000 + 800_000 * _wave(t, 11.0))}}

    return {"weather": weather, "finance": finance, "hn": hn, "news": news, "system": system}


# --- P0: the projects list's two demo repos (real temp repositories, so the git widget has something to read) -------------

DEMO_REPOS = (  # (salted-hash-shaped id, folder, name, second branch): the names are `names` data (privacy scan)
    ("h:d3a0c0ffee000001", "mission-control", "Mission Control (demo)", "feature/demo-widgets"),
    ("h:d3a0c0ffee000002", "website", "Website (demo)", "redesign/landing-page"),
)
DEMO_PRS = (  # wi-c: the fake gh's open PRs in the first demo repo (one normal, one draft); the second has "gh missing"
    {"number": 12, "title": "Demo Secret PR Widget Polish", "isDraft": False, "headRefName": "feature/demo-widgets"},
    {"number": 14, "title": "Demo Secret PR Draft Layout", "isDraft": True, "headRefName": "draft/layout-idea"},
)


def demo_gh_runner(args: list, cwd: str, env: dict, timeout: float) -> bytes:
    """wi-c: create_app's `gh_runner` in the demo: gh is never started. The first demo repo has DEMO_PRS; any other
    folder answers as if gh were not installed."""
    if Path(cwd).name == DEMO_REPOS[0][1]:
        return json.dumps(list(DEMO_PRS)).encode()
    raise git_status.GhMissing()


def demo_git_agents(view, repo_ids):
    """wi-c: create_app's `git_agents` in the demo: the real count (git_status.agents_by_repo on the demo's agents
    store), with the first demo repo standing in for demo_agents' launch repo (its launches name DEMO_LAUNCH_REPO). The
    second has no launch: "none seen yet"."""
    alias = {DEMO_REPOS[0][0]: demo_agents.DEMO_LAUNCH_REPO}
    found = git_status.agents_by_repo(view, [alias.get(repo, repo) for repo in repo_ids])
    return {repo: found[alias.get(repo, repo)] for repo in repo_ids}
GIT_TIMEOUT_S = 60.0
GIT_DATE = "2026-11-01T12:00:00+00:00"  # fixed author and committer dates: the same commits (and hashes) on every start
GIT_ENV = {  # no user or system config (no hooks, signing, fsmonitor daemon or autocrlf): the same repos on any machine
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Demo Author", "GIT_AUTHOR_EMAIL": "demo@example.invalid", "GIT_AUTHOR_DATE": GIT_DATE,
    "GIT_COMMITTER_NAME": "Demo Author", "GIT_COMMITTER_EMAIL": "demo@example.invalid", "GIT_COMMITTER_DATE": GIT_DATE,
}


def _git(git: str, repo: Path, *args: str) -> None:
    """One git command in `repo`: an argument list (no shell), a timeout, no window, no inherited config."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run([git, "-C", str(repo), *args], env={**env, **GIT_ENV}, check=True, timeout=GIT_TIMEOUT_S,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def make_demo_repos(parent: Path, git: str | None = None) -> list[tuple[str, str, str]]:
    """The two demo repos under `parent` (the demo's temp directory, removed at exit), as (id, path, name). Each has one
    commit on main, a second branch checked out, one modified and one untracked file. Git comes from PATH; without it,
    or if a command fails, the list is empty and one line says so (never a path)."""
    git = git if git is not None else shutil.which("git")
    if git is None:
        print("demo server: git not found on PATH; the projects list is empty", flush=True)
        return []
    made = []
    try:
        for repo_id, folder, name, branch in DEMO_REPOS:
            repo = parent / folder
            (repo / "src").mkdir(parents=True)
            _git(git, repo, "init", "-q", "-b", "main")
            (repo / "README.md").write_bytes(f"# {name}\n\nA demo repository for the dashboard.\n".encode())
            (repo / "src" / "app.txt").write_bytes(b"first version\n")
            _git(git, repo, "add", "-A")
            _git(git, repo, "commit", "-q", "-m", "Initial commit")
            _git(git, repo, "checkout", "-q", "-b", branch)
            _git(git, repo, "remote", "add", "origin", f"https://github.com/example-demo/{folder}.git")  # wi-c: never fetched
            if repo_id == DEMO_REPOS[0][0]:  # wi-c: one commit ahead of a (local) upstream, so the card shows the arrows
                (repo / "CHANGELOG.md").write_bytes(b"- demo widgets\n")
                _git(git, repo, "add", "CHANGELOG.md")
                _git(git, repo, "commit", "-q", "-m", "Demo widgets")
                _git(git, repo, "branch", "-q", "--set-upstream-to=main")
            (repo / "src" / "app.txt").write_bytes(b"first version\nwork in progress\n")  # modified, not staged
            (repo / "notes.txt").write_bytes(b"an untracked file\n")  # untracked
            made.append((repo_id, str(repo), name))
        write_demo_docs(made)  # wi-e: the stage progress docs (one progress.md, one briefs folder)
    except (OSError, subprocess.SubprocessError) as exc:  # a failed or timed-out git, a file error: the type only
        print(f"demo server: the demo repos could not be made ({type(exc).__name__}); the projects list is empty", flush=True)
        return []
    return made


# --- wi-e (W4): the demo repos' stage progress docs ------------------------------------------------------------------------
DEMO_PROGRESS = (  # the first demo repo's docs/progress.md: its block, plus a brief for step_id demo-k (the strip)
    "# Progress\n\nThe planner keeps the block below current.\n\n"
    "```progress\nstage: 5\nsub-stage: 5.2\nstep: Demo Secret Step Kilo\nstate: building\nupdated: 2026-11-20\n"
    "step_id: demo-k\n```\n"
)
DEMO_BRIEF_TIME = 1_793_620_800.0  # 2026-11-02 UTC: the older brief's mtime (the demo docs are not committed)


def write_demo_docs(repos: list[tuple[str, str, str]]) -> None:
    """The docs the stage progress card reads, in the two demo repos (wi-e): the first gets a `docs/progress.md` (and the
    brief its step_id names), the second only `docs/briefs/` (an older brief, then a newer one with its report). They
    are left out of git (`.git/info/exclude`) so the git card's demo counts stay as P0 made them; the briefs fallback
    then dates them by mtime."""
    if len(repos) < 2:
        return
    first, second = Path(repos[0][1]), Path(repos[1][1])
    (first / "docs" / "briefs").mkdir(parents=True)
    (first / "docs" / "progress.md").write_bytes(DEMO_PROGRESS.encode())
    (first / "docs" / "briefs" / f"{DEMO_HIDDEN_BRIEF}.md").write_bytes(b"# Brief demo-k\n")
    briefs = second / "docs" / "briefs"
    briefs.mkdir(parents=True)
    (briefs / "demo-a-first-plan.md").write_bytes(b"# Brief demo-a\n")
    os.utime(briefs / "demo-a-first-plan.md", (DEMO_BRIEF_TIME, DEMO_BRIEF_TIME))
    (briefs / f"{DEMO_STEP_NAMES[1]}.md").write_bytes(b"# Brief demo-b\n")
    (briefs / "demo-b-report.md").write_bytes(b"# Report demo-b\n")
    for repo in (first, second):
        (repo / ".git" / "info").mkdir(exist_ok=True)
        with open(repo / ".git" / "info" / "exclude", "ab") as exclude:
            exclude.write(b"/docs/\n")


# --- wi-d: a fixture test-run record per demo repo (the Build and test health card) ------------------------------------
# Mission Control (demo): every suite green, one flaky pytest test (failed, then passed on the same commit).
# Website (demo): a failing Playwright run and a cut-short pytest run (Ctrl+C). Times are relative to the write.
DEMO_COMMITS = ("d3a0c0ffee" * 4, "c0ffeed3a0" * 4)
DEMO_FLAKY_ID = "tests/test_stream.py::test_reconnect_after_drop"
DEMO_FAILED_E2E = ("e2e/checkout.spec.ts > pays with a saved card", "e2e/nav.spec.ts > opens the menu on a phone")
DEMO_TEST_RUNS = {  # folder -> [(suite, minutes ago it ended, duration s, passed, failed, errors, skipped, exit, cut short, commit, failed ids)]
    "mission-control": [
        ("pytest", 2 * 24 * 60, 305.2, 412, 1, 0, 3, 1, False, 0, (DEMO_FLAKY_ID,)),
        ("pytest", 2 * 24 * 60 - 30, 301.7, 413, 0, 0, 3, 0, False, 0, ()),
        ("pytest", 12, 312.4, 413, 0, 0, 3, 0, False, 1, ()),
        ("vitest", 40, 61.8, 1995, 0, 0, 0, 0, False, 1, ()),
        ("playwright", 3 * 60, 420.0, 64, 0, 0, 2, 0, False, 1, ()),
    ],
    "website": [
        ("pytest", 24 * 60, 41.3, 88, 0, 0, 0, 0, False, 0, ()),
        ("pytest", 25, 19.6, 41, 0, 0, 0, 2, True, 1, ()),
        ("vitest", 60, 12.9, 230, 0, 0, 1, 0, False, 1, ()),
        ("playwright", 18, 96.5, 30, 2, 0, 0, 1, False, 1, DEMO_FAILED_E2E),
    ],
}


def write_demo_test_records(repos: list[tuple[str, str, str]], now: datetime | None = None) -> None:
    """`<repo>/.mc/test-runs.jsonl` for each demo repo (DEMO_TEST_RUNS), in the record's own line format, with `.mc/`
    in the repo's .git/info/exclude so the git widget's counts do not change. Never raises (one line if it fails)."""
    from tools import test_record_pytest as record

    now = now or datetime.now(timezone.utc)
    try:
        for _, path, _ in repos:
            repo = Path(path)
            lines = []
            for n, (suite, ago, duration, passed, failed, errors, skipped, code, cut, commit, ids) in enumerate(
                    DEMO_TEST_RUNS.get(repo.name, ())):
                run = f"00000000-0000-4000-8000-{n:012d}"
                started = record.utc_iso(now - timedelta(minutes=ago, seconds=duration))
                lines.append(record.build_line({"v": 1, "suite": suite, "run": run, "event": "start", "started_at": started}))
                lines.append(record.build_line({
                    "v": 1, "suite": suite, "run": run, "event": "end", "started_at": started, "duration_s": duration,
                    "passed": passed, "failed": failed, "errors": errors, "skipped": skipped, "exit": code,
                    "cut_short": cut, "commit": DEMO_COMMITS[commit], "dirty": False if suite == "pytest" else None,
                    "failed_ids": list(ids)}))
            (repo / record.RECORD_DIR).mkdir(exist_ok=True)
            (repo / record.RECORD_DIR / record.RECORD_NAME).write_bytes(b"".join(line for line in lines if line))
            (repo / ".git" / "info").mkdir(exist_ok=True)
            with open(repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as exclude:
                exclude.write("\n.mc/\n")
    except OSError as exc:
        print(f"demo server: the demo test records could not be written ({type(exc).__name__})", flush=True)


class DemoProjects:
    """The demo's projects loader (create_app's `projects_loader`): launch settings listing the two demo repos. `main()`
    makes them at start (`ensure`); an app built without `main()` (the tests) makes them on the first read. A failed
    attempt (no git, or a git call that stalled past its timeout) is not kept: the next read tries again."""

    def __init__(self, parent: Path):
        self.parent = parent
        self._lock = threading.Lock()
        self._repos: list[tuple[str, str, str]] | None = None

    def ensure(self) -> list[tuple[str, str, str]]:
        with self._lock:
            if not self._repos:
                self._repos = make_demo_repos(self.parent)
                write_demo_test_records(self._repos)  # wi-d: each repo's .mc/test-runs.jsonl
            return self._repos

    def __call__(self):
        from core.agents import launcher  # read-only use of the launcher's types

        settings = launcher.LaunchSettings(repos=tuple(launcher.Repo(*repo) for repo in self.ensure()), status="file")
        doc = launcher.approval_doc(settings)  # wi-a F1: the demo's own approval block (the real one is Hello-signed)
        approved = launcher.Approval(doc, launcher.doc_sha256(doc), "00000000-0000-4000-8000-000000000000", "0" * 32,
                                     "ZGVtbw==")
        return replace(settings, approved=approved)


def remove_tree(path: Path) -> None:
    """shutil.rmtree that also removes read-only files (git writes its objects read-only on Windows); never raises."""
    import stat

    def clear_and_retry(function, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=clear_and_retry)


def with_scenario(scenario: str, fetcher, source: str | None = None):
    """Wrap a fetcher so its calls follow the scenario (calls are counted per source, thread-safely). `source` names the
    fetcher's source: the leak scenarios fail only `finance`."""
    calls = itertools.count(1)
    lock = threading.Lock()

    def run(*args) -> dict:  # the settings of weather and finance, when the app passes them, go on to the fetcher
        with lock:
            n = next(calls)
        if scenario == "slow":
            time.sleep(SLOW_S)
        if scenario == "unavailable":
            raise SourceUnavailable("demo: source unavailable")
        if scenario == "stale" and n > 1:
            raise SourceUnavailable("demo: source went down")
        if source == "finance" and scenario == "leak-unavailable":
            raise SourceUnavailable(LEAK_ERROR)
        if source == "finance" and scenario == "leak-stale" and n > 1:
            raise SourceUnavailable(LEAK_ERROR)
        if scenario == "error" and n % 2 == 0:
            raise SourceUnavailable("demo: source flaked")
        return fetcher(*args)

    return run


# --- sample files in a temp directory ------------------------------------------------------------------------------------


def read_completed_flags(path: Path) -> dict[str, bool]:
    """{task name: has a completed flag} for the task lines of a demo deadlines file ({} if it cannot be read)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    flags = {}
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) >= 4 and not line.lstrip().startswith("#"):
            flags[parts[0]] = len(parts) >= 5 and parts[4].upper() in COMPLETED_FLAGS
    return flags


def write_deadlines(path: Path, now: datetime | None = None, keep_flags: dict[str, bool] | None = None) -> Path:
    """The demo deadlines file: one task per state, times relative to `now` (local, naive), written atomically (a temp file
    in the same directory, then os.replace) so a reader never sees half a file. `keep_flags` ({name: completed}) carries
    over what the user marked or unmarked in the app since the last write, so a rewrite does not undo a click."""
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    hour = timedelta(hours=1)

    def stamp(offset: timedelta) -> str:
        return (now + offset).strftime("%Y-%m-%d %H:%M")

    plan = [  # (start offset, deadline offset, flag): pending, green, yellow, red, grace, completed, invalid range
        (2 * hour, 26 * hour, ""),
        (-1 * hour, 23 * hour, ""),
        (-30 * hour, 20 * hour, ""),
        (-24 * hour, 1.5 * hour, ""),
        (-5 * hour, -10 * timedelta(minutes=1), ""),
        (-3 * hour, 6 * hour, " | COMPLETED"),
        (3 * hour, 3 * hour, ""),
    ]
    lines = ["# Demo deadlines: Task Name | Alias | Start | Deadline [| COMPLETED]; times are relative to the last rewrite"]
    for name, alias, (start, deadline, flag) in zip(DEADLINE_NAMES, SEMIPRIVATE_ALIASES, plan, strict=True):
        if keep_flags is not None and name in keep_flags:
            flag = " | COMPLETED" if keep_flags[name] else ""
        lines.append(f"{name} | {alias} | {stamp(start)} | {stamp(deadline)}{flag}")
    text = "\n".join(lines) + "\n"  # 5.3 FX1: the one safe save; os.linesep line ends, as the old text-mode write gave
    atomic_write.write_bytes(path, text.replace("\n", os.linesep).encode("utf-8"), temp_suffix=".tmp")
    return path


def keep_deadlines_fresh(path: Path, interval_s: float, stop: threading.Event, now=None) -> threading.Thread:
    """Rewrite the deadlines file every `interval_s` on a daemon thread until `stop` is set, so every state stays present
    for hours (a one-off file would drift: grace disappears after about 50 minutes, red turns into grace after 1.5 hours)."""

    def run() -> None:
        while not stop.wait(interval_s):
            try:
                write_deadlines(path, now() if now else None, read_completed_flags(path))
            except OSError:  # the file is being read or the directory is gone: the next round tries again
                pass

    thread = threading.Thread(target=run, name="demo-deadlines", daemon=True)
    thread.start()
    return thread



def keep_log_growing(path: Path, interval_s: float, stop: threading.Event, now=None) -> threading.Thread:
    """Append a log line every `interval_s` on a daemon thread until `stop` is set (`DEMO_LIVE_LOG=1`): the log widget then
    visibly grows. The lines use the real format and the same private words as the sample log."""

    def run() -> None:
        for n in itertools.count(1):
            if stop.wait(interval_s):
                return
            moment = now() if now else datetime.now()
            try:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(f"[{moment:%H:%M:%S}] [DEMO] [BACKEND] Heartbeat {n}: {LOG_WORDS[n % 3]} processed\n")
            except OSError:  # the file is being read: the next round tries again
                pass

    thread = threading.Thread(target=run, name="demo-log", daemon=True)
    thread.start()
    return thread


def write_sample_files(directory: Path, now: datetime | None = None) -> dict:
    """deadlines.txt (one task per state, times relative to `now`, local time), deadlines_archive.txt (both line formats)
    and pipeline.log (about 30 lines in the real format) in `directory`. Returns the three paths."""
    now = (now or datetime.now()).replace(second=0, microsecond=0)

    def stamp(offset: timedelta) -> str:
        return (now + offset).strftime("%Y-%m-%d %H:%M")

    hour = timedelta(hours=1)
    deadlines = write_deadlines(directory / "deadlines.txt", now)
    archive = directory / "deadlines_archive.txt"
    archived_at = now - 2 * hour
    archive.write_text(
        f"[{archived_at:%Y-%m-%d %H:%M:%S}] COMPLETED / PRUNED (>1H POST-DEADLINE): {ARCHIVED_NAMES[0]} | DemoAlias-H | "
        f"{stamp(-30 * hour)} | {stamp(-3 * hour)}\n"
        f"[{archived_at - hour:%Y-%m-%d %H:%M:%S}] COMPLETED (100% Score): {ARCHIVED_NAMES[1]} | DemoAlias-I | "
        f"{stamp(-40 * hour)} | {stamp(-5 * hour)}\n", encoding="utf-8")

    log = []
    tags = [("DASHBOARD", "CLAUDE"), ("PIPELINE", "GEMINI"), ("DASHBOARD", "CLAUDE"), ("V2", "BACKEND"), ("PIPELINE",)]
    messages = [f"Step {n} finished: {LOG_WORDS[n % 3]} processed" for n in range(29)]
    messages[7] = f"Step 7 raised a warning about {LOG_WORDS[0]}"
    for n, message in enumerate(messages):
        moment = now - timedelta(seconds=(len(messages) - n) * 37)
        log.append(f"[{moment:%H:%M:%S}] " + " ".join(f"[{tag}]" for tag in tags[n % len(tags)]) + f" {message}")
    log.insert(12, "    continued on a second line: this fragment re-joins the entry above")  # no timestamp: joins the previous entry
    log.insert(0, "stray line without a timestamp")
    pipeline = directory / "pipeline.log"
    pipeline.write_text("\n".join(log) + "\n", encoding="utf-8")
    return {"deadlines_path": deadlines, "archive_path": archive, "pipeline_log_path": pipeline}


# --- building and running the app ---------------------------------------------------------------------------------------


def build_app(scenario: str, directory: Path, *, elapsed=None, now=None, **overrides):
    """The real app with the fake fetchers of `scenario` and the sample files in `directory`. `overrides` go to
    create_app (the tests pass faster intervals, start_refresher and allowed_hosts)."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")
    fetchers = {name: with_scenario(scenario, fetcher, name) for name, fetcher in make_fetchers(elapsed, now).items()}
    settings = {**INTERVALS, **write_sample_files(directory), "prune_enabled": False,
                "fetch_timeout_s": 30.0, "settings_path": directory / "dashboard-settings.json", "layouts_path": directory / "dashboard-layouts.json", "geocoder": demo_geocoder,
                "station_finder": demo_station_finder, "ticker_fetcher": demo_ticker_fetcher}
    settings.setdefault("agents", demo_agents.demo_config(directory))  # A3: a synthetic store and the demo signer's key
    settings.setdefault("autostart", demo_agents.demo_autostart(directory, settings["agents"].collector))  # A7: in memory
    settings.setdefault("projects_verify", lambda: True)  # wi-a F1: no collector in the demo; its repos count as approved
    settings.setdefault("projects_loader", DemoProjects(directory))  # P0: two temp repos, made by main() at start
    settings.setdefault("gh_runner", demo_gh_runner)  # wi-c: a fake gh (never started in the demo)
    settings.setdefault("git_agents", demo_git_agents)  # wi-c: the real count, the first repo as the demo launch repo
    settings.setdefault("git_interval_s", 10.0)  # wi-c: a change in a demo repo shows within 10 s
    settings.update(overrides)
    app = server.create_app(
        weather_fetcher=fetchers["weather"], finance_fetcher=fetchers["finance"], hn_fetcher=fetchers["hn"],
        news_fetcher=fetchers["news"], system_fetcher=fetchers["system"],
        **{"allowed_origins": server.DEFAULT_ALLOWED_ORIGINS | server.dev_origins_from_env(), **settings})
    # wi-c: the git source follows the scenario like the five others (create_app builds its fetcher, so it is wrapped here)
    git_source = app.state.refresher._sources[server.GIT]
    app.state.refresher._sources[server.GIT] = replace(git_source, fetcher=with_scenario(scenario, git_source.fetcher, "git"))
    demo_agents.add_demo_routes(app, settings["agents"])  # A4: the e2e's late waiting runs (demo stand-in only)
    demo_agents.add_autostart_reset_route(app, settings.get("autostart"), settings["agents"])  # B9a: the A7 spec's reset
    demo_loops.add_loop_routes(app)  # s5-c6: the loop routes from the fixtures (ahead of any real loop route)
    demo_timeline.add_timeline_routes(app)  # 5.2 U3: the timeline answer (its own file, beside U1's demo_loops)
    return app


def scenario_from_env() -> str:
    scenario = os.environ.get("DEMO_SCENARIO", "ok")
    if scenario not in SCENARIOS:
        sys.exit("invalid DEMO_SCENARIO: it must be one of " + ", ".join(SCENARIOS))
    return scenario


TEMP_PREFIX = "dashboard-demo-"
OWNER_FILE = "owner.pid"
STALE_WITHOUT_OWNER_S = 3600.0
DEADLINES_REFRESH_S = 300.0
LIVE_LOG_S = 15.0


def sweep_stale_dirs(parent: Path, now: float | None = None) -> list[str]:
    """Remove demo temp directories left by a demo that was killed (their private sample strings must not pile up).
    Only direct children of `parent` that are real directories (never a link or junction) named `dashboard-demo-*` are
    considered, and one is removed only when its owner is gone: its `owner.pid` names a process that no longer runs, or
    it has none and is older than an hour. A demo that is running (another slot) is never touched."""
    import psutil

    now = time.time() if now is None else now
    removed = []
    for entry in parent.iterdir():
        try:
            if not entry.name.startswith(TEMP_PREFIX) or entry.is_symlink() or entry.is_junction() or not entry.is_dir():
                continue
            try:
                alive = psutil.pid_exists(int((entry / OWNER_FILE).read_text().strip()))
            except (OSError, ValueError):
                alive = now - entry.stat().st_mtime < STALE_WITHOUT_OWNER_S  # no readable owner: judge by age
            if not alive:
                remove_tree(entry)
                removed.append(entry.name)
        except OSError:
            continue
    return removed


def _exit_on_signal(signum, frame):
    """Ctrl+Break / SIGTERM: uvicorn restores the previous handler and re-raises the signal when it has shut down, and the
    default one would end the process without running main()'s `finally` (the temp directory would stay). SystemExit
    makes the exit an ordinary one: the finally runs and the process ends with the same code the default gives."""
    raise SystemExit(3 if signum == getattr(signal, "SIGBREAK", None) else 128 + int(signum))


def main(argv=None) -> None:
    arguments = server.parse_args(sys.argv[1:] if argv is None else argv)
    scenario = scenario_from_env()
    port = server.port_from_env(DEFAULT_DEMO_PORT)
    sweep_stale_dirs(Path(tempfile.gettempdir()))
    directory = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    stop = threading.Event()
    log_thread = None
    try:
        (directory / OWNER_FILE).write_text(str(os.getpid()), encoding="ascii")
        for name in ("SIGBREAK", "SIGTERM"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), _exit_on_signal)
        projects = DemoProjects(directory)
        application = build_app(scenario, directory, projects_loader=projects)
        projects.ensure()  # the demo repos exist from the start (the git widget reads them)
        keep_deadlines_fresh(directory / "deadlines.txt", DEADLINES_REFRESH_S, stop)
        demo_agents.start_keep_alive(application)  # B4: the demo's working runs never turn "stuck" in a long e2e run
        if os.environ.get("DEMO_LIVE_LOG") == "1":
            log_thread = keep_log_growing(directory / "pipeline.log", LIVE_LOG_S, stop)
        print(f"demo server: scenario {scenario!r} on http://{server.HOST}:{port} (files in a temp directory, removed at exit)", flush=True)
        server.serve(application, port, exit_on_stdin_eof=arguments.exit_on_stdin_eof)
    finally:
        stop.set()
        if log_thread is not None:
            log_thread.join(timeout=1.0)  # an append in flight would hold pipeline.log open and keep the directory
        remove_tree(directory)


if __name__ == "__main__":
    main()
