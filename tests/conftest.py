import hashlib
import os
import socket
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import pytest
import yfinance

NETWORK_GUARD_MESSAGE = "network access in tests"

pytest_plugins = ["tools.test_record_pytest",  # wi-d: this session's line in <main checkout>/.mc/test-runs.jsonl
                  "tools.test_queue"]  # 5.2 TQ: a heavy run waits for the one heavy-run slot, early in pytest_configure


@pytest.fixture(autouse=True)
def _no_test_record_from_children(monkeypatch):
    """wi-d: a child pytest a test starts (test_tsafe's runs in this repo, say) must never write into the real record:
    inside a test the record is off. The session's own lines are written outside any test (the plugin read the switch
    at session start); the plugin's own tests turn it back on for their temp projects only."""
    monkeypatch.setenv("MC_TEST_RECORD", "0")
    monkeypatch.setenv("MC_TEST_QUEUE", "0")  # 5.2 TQ: nor does a child run wait for the heavy-run slot (tests of the queue itself pass their own env)


@pytest.fixture(autouse=True)
def _no_real_settings_file(monkeypatch):
    """create_app's default widget settings file is the real dashboard-settings.json: no test may read or write it. A test that
    wants a file passes its own settings_path (under tmp_path)."""
    import server

    monkeypatch.setattr(server, "SETTINGS_FILE", None)
    monkeypatch.setattr(server, "LAYOUTS_FILE", None)  # (the real dashboard-layouts.json: same rule)
@pytest.fixture(autouse=True)
def _git_timeout_below_the_test_timeout(monkeypatch):
    """git on this machine occasionally hangs (seen: stuck `git init`/`show` processes). The launcher's own git timeout
    (60 s) is longer than pytest's per-test timeout (30 s, pytest.ini), so a hang used to abort the whole run. In tests it
    is 20 s: a hang ends that git call (code 126, tree killed by pid) and fails one test at most. (It was 10 s until
    step TS: a burst of slow git calls under -n 8 failed six tests at once; 20 s stays below the 30 s test timeout.)"""
    from core.agents import launcher

    monkeypatch.setattr(launcher, "GIT_TIMEOUT_S", 20.0)


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
_real_gethostbyname = socket.gethostbyname
_real_gethostbyname_ex = socket.gethostbyname_ex


def _blocked(*args, **kwargs):
    raise RuntimeError(NETWORK_GUARD_MESSAGE)


def _is_loopback(address) -> bool:
    return isinstance(address, tuple) and len(address) > 0 and address[0] in LOOPBACK_HOSTS


def _guarded_connect(self, address):
    if not _is_loopback(address):
        raise RuntimeError(NETWORK_GUARD_MESSAGE)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if not _is_loopback(address):
        raise RuntimeError(NETWORK_GUARD_MESSAGE)
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host not in LOOPBACK_HOSTS:
        raise RuntimeError(NETWORK_GUARD_MESSAGE)
    return _real_getaddrinfo(host, *args, **kwargs)


def _guarded_gethostbyname(host):
    if host not in LOOPBACK_HOSTS:
        raise RuntimeError(NETWORK_GUARD_MESSAGE)
    return _real_gethostbyname(host)


def _guarded_gethostbyname_ex(host):
    if host not in LOOPBACK_HOSTS:
        raise RuntimeError(NETWORK_GUARD_MESSAGE)
    return _real_gethostbyname_ex(host)


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Fail loudly on any real network use, unless the test is marked `live`.

    Loopback (127.0.0.1, ::1, localhost) is allowed: asyncio's Windows event loop builds
    its self-pipe with a loopback connect(), so without this no event loop (and no
    TestClient) can start. Every other host is blocked, DNS lookups included: they happen
    before connect(), so without that a missing mock would surface as a DNS error instead
    of the guard error.

    Known gap: asyncio's own loop.sock_connect on the Windows proactor goes around
    socket.connect. Nothing in this project uses it.

    yfinance makes its HTTP calls through curl_cffi (libcurl), which bypasses
    Python sockets, so Ticker and download are replaced as well. A test that
    needs a ticker patches `core.finance.yf.Ticker` with a fake, which wins
    because it is applied after this fixture.
    """
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", _guarded_gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", _guarded_gethostbyname_ex)
    monkeypatch.setattr(yfinance, "Ticker", _blocked)
    monkeypatch.setattr(yfinance, "download", _blocked)


# --- T-SAFE: the real deadline files must never change during a test run ----------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REAL_DEADLINE_FILES = (PROJECT_ROOT / "deadlines.txt", PROJECT_ROOT / "deadlines.txt.bak", PROJECT_ROOT / "deadlines_archive.txt", PROJECT_ROOT / "dashboard-settings.json", PROJECT_ROOT / "dashboard-layouts.json")  # (the last two: the widget settings and the layouts)


def snapshot_files(paths) -> dict:
    """{path name: (sha256, mtime_ns) or None if absent}. Read-only; never prints contents."""
    snapshot = {}
    for path in paths:
        try:
            data = path.read_bytes()
            snapshot[path.name] = (hashlib.sha256(data).hexdigest(), path.stat().st_mtime_ns)
        except FileNotFoundError:
            snapshot[path.name] = None
    return snapshot


def read_originals(paths) -> dict:
    """{path: bytes or None if absent}. The files are small; kept in memory so they can be restored."""
    originals = {}
    for path in paths:
        try:
            originals[path] = path.read_bytes()
        except FileNotFoundError:
            originals[path] = None
    return originals


def _unique_backup_path(path: Path, stamp: str) -> Path:
    candidate = path.with_name(f"{path.name}.tsafe-{stamp}")
    counter = 1
    while candidate.exists():
        counter += 1
        candidate = path.with_name(f"{path.name}.tsafe-{stamp}-{counter}")
    return candidate


def restore_if_changed(originals: dict, stamp: str | None = None) -> list[dict]:
    """Put back any file whose bytes differ from `originals` (delete one that did not exist).

    The changed bytes are never discarded: they are first saved to a uniquely named sibling,
    `<name>.tsafe-<YYYYmmdd-HHMMSS>`, and the original is restored through a temp file plus
    os.replace. Each file has its own try, so one failure cannot skip the other. If the backup
    cannot be written, the file is left as it is. Returns one dict per changed file:
    {"name", "backup" (name or None), "error" (exception type or None)}.
    """
    stamp = stamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    results = []
    for path, data in originals.items():
        backup = None
        try:
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = None
            if current == data:
                continue
            if current is not None:
                backup = _unique_backup_path(path, stamp)
                backup.write_bytes(current)
            if data is None:
                path.unlink(missing_ok=True)
            else:
                fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".tsafe-restore-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                    os.replace(temp_name, path)
                except BaseException:
                    Path(temp_name).unlink(missing_ok=True)
                    raise
            results.append({"name": path.name, "backup": backup.name if backup else None, "error": None})
        except Exception as exc:  # noqa: BLE001 - reported in the failure message
            results.append({"name": path.name, "backup": backup.name if backup and backup.exists() else None,
                            "error": type(exc).__name__})
    return results


def guard_files(paths):
    """Generator behind the session fixture (a plain function so tests can drive it with tmp paths)."""
    before = snapshot_files(paths)
    originals = read_originals(paths)
    yield
    after = snapshot_files(paths)
    results = restore_if_changed(originals)
    touched = {r["name"] for r in results}
    mtime_only = [name for name in before if before[name] != after[name] and name not in touched]
    if results or mtime_only:
        parts = []
        for r in results:
            text = r["name"]
            if r["backup"]:
                text += f" (the changed bytes were saved to {r['backup']})"
            text += f"; RESTORE FAILED: {r['error']}" if r["error"] else "; original restored"
            parts.append(text)
        parts += [f"{name} (modified time changed)" for name in mtime_only]
        pytest.fail("real project files changed during the test run: " + "; ".join(parts), pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def _real_deadline_files_untouched():
    """Protect the user's real deadlines.txt / deadlines_archive.txt, then fail if they changed.

    The starting bytes are kept in memory. If a file changed (or vanished) during the run, the
    changed bytes are saved to `<name>.tsafe-<timestamp>`, the original is restored, and the
    session is failed afterwards. Tests must use tmp_path. (If the V1 app or an editor saves the
    file during the run, this fails too: your edit is in the .tsafe- file; re-run with V1 closed.)
    """
    yield from guard_files(REAL_DEADLINE_FILES)


# --- wi-b: no deadlines writer may ever be aimed at a real file --------------------------------------------------------
#
# The session guard above restores a real file after the fact; this one stops the write before it happens. Every writer
# in core.deadlines is wrapped (the add / edit / remove core, marking, the backup, the swap, pruning) and fails the test
# if a path it was given resolves to deadlines.txt, deadlines.txt.bak or deadlines_archive.txt in server.ROOT (read at
# call time) or in the main checkout. Only resolved paths are compared: those files are never opened.

REAL_DEADLINE_NAMES = ("deadlines.txt", "deadlines.txt.bak", "deadlines_archive.txt")
_main_checkout_cache: list = []


def main_checkout_root():
    """The main checkout's folder (the parent of git's common dir; a worktree shares it), or None when git cannot say.
    Asked once per session, with an argument list and a 10 s timeout."""
    if not _main_checkout_cache:
        root = None
        try:
            import children  # tests/children.py: the child dies with this run (test_children's rule)

            done = children.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=PROJECT_ROOT,
                                capture_output=True, text=True, timeout=10)
            if done.returncode == 0 and done.stdout.strip():
                root = Path(done.stdout.strip()).resolve().parent
        except (OSError, subprocess.SubprocessError):
            pass
        _main_checkout_cache.append(root)
    return _main_checkout_cache[0]


def real_deadline_paths() -> set:
    import server

    roots = {Path(server.ROOT).resolve()}
    main = main_checkout_root()
    if main is not None:
        roots.add(main)
    return {(root / name).resolve() for root in roots for name in REAL_DEADLINE_NAMES}


def refuse_real_deadline_paths(*paths) -> None:
    real = real_deadline_paths()
    for path in paths:
        if path is not None and Path(path).resolve() in real:
            pytest.fail(f"a deadlines writer was aimed at the real {Path(path).name}: tests must use tmp_path", pytrace=False)


# writer name -> (positional indexes, keyword names) of the paths it writes, and whether it also writes path + ".bak"
DEADLINE_WRITERS = {
    "_change": ((0,), ("path",), True),
    "set_task_completed": ((0,), ("path",), True),
    "_ensure_backup": ((0,), ("path",), True),
    "_replace_if_unchanged": ((0,), ("path",), False),
    "prune_expired": ((0, 1), ("path", "archive_path"), False),
    "_prune_locked": ((0, 1), ("path", "archive_path"), False),
}


@pytest.fixture(scope="session", autouse=True)
def _main_checkout_known():
    """Ask git for the main checkout once, before any test can stub subprocess."""
    main_checkout_root()


@pytest.fixture(autouse=True)
def _deadline_writers_never_aim_at_real_files(monkeypatch):
    from core import deadlines

    def guarded(real, positions, names, writes_backup):
        def writer(*args, **kwargs):
            paths = [args[i] for i in positions if i < len(args)] + [kwargs.get(n) for n in names]
            if writes_backup:
                paths += [deadlines.backup_path(Path(p)) for p in paths if p is not None]
            refuse_real_deadline_paths(*paths)  # before the real writer runs: nothing is written
            return real(*args, **kwargs)

        writer.__wrapped__ = real
        return writer

    for name, (positions, names, writes_backup) in DEADLINE_WRITERS.items():
        monkeypatch.setattr(deadlines, name, guarded(getattr(deadlines, name), positions, names, writes_backup))


# --- TS: under pytest-xdist, the slow tests are shared out evenly from the start (tests/xdist_order.py) ---------------
from xdist_order import pytest_collection_modifyitems, pytest_configure_node  # noqa: E402,F401  (hooks)


@pytest.fixture(scope="session", autouse=True)
def _loop_harness_templates(tmp_path_factory):
    """TS: the C5b loop harness copies its two toy repos from ones built once per session (loop_wiring_harness's
    from_template), in this session's own temp folder: under xdist each worker has its own, never shared."""
    # imported at collection by the tests that use it, else not needed; under either name (test_restart_c2b imports
    # it as tests.loop_wiring_harness, a second module object)
    modules = [m for m in (sys.modules.get("loop_wiring_harness"), sys.modules.get("tests.loop_wiring_harness")) if m]
    if modules:
        root = tmp_path_factory.mktemp("lh-templates")
        for module in modules:
            module.TEMPLATE_ROOT = root
    yield
    for module in modules:
        module.TEMPLATE_ROOT = None


@pytest.fixture(autouse=True)
def _progress_reader_restored(monkeypatch):
    """5.2 TP: the demo server swaps the views' test-progress reader (eta.PROGRESS) for its own stand-in checkout. A test
    that runs the demo in-process left it swapped, and a later test of the default reader on the same xdist worker
    failed (seen on the AS merge, 2026-12-01). monkeypatch restores it after every test."""
    from core.agents import eta

    monkeypatch.setattr(eta, "PROGRESS", eta.PROGRESS)


@pytest.fixture(autouse=True)
def _no_prune_from_the_environment(monkeypatch):
    """A developer's shell setting must never enable pruning in tests: pass prune_enabled=True instead."""
    monkeypatch.delenv("DASHBOARD_V2_PRUNE", raising=False)


@pytest.fixture(autouse=True)
def _shadow_steps_inline(monkeypatch):
    """S4-perf F2: an AgentsView runs each shadow rebuild step on a daemon thread, off its lock. Tests run the step in the
    refreshing caller instead (still after the lock is let go), so a rebuild advances one step per refresh, as the HC-app
    tests count it. The background runner has its own tests (tests/test_agents_perf.py passes it explicitly)."""
    from core.agents import api as agents_api
    monkeypatch.setattr(agents_api, "SHADOW_RUNNER", agents_api.run_inline)
    # s4-fix2: no catch-up loop either, so a behind view reads one slice per refresh as the tests count it (its own tests
    # pass a runner explicitly: tests/test_agents_fix2.py)
    monkeypatch.setattr(agents_api, "CATCH_UP_RUNNER", agents_api.run_never)


# --- the real GCP service-account key must never be opened by a test ----------------------------------------------------
#
# An audit hook on the interpreter's "open" event sees EVERY way of opening a file from Python: builtins.open, io.open,
# os.open, Path.open / read_text / read_bytes, and libraries (google-auth's from_service_account_file uses io.open).
# Audit hooks cannot be removed, so the hook is installed once and checks a flag: it is armed for every test except the
# opt-in live tests (the one place the real key is used). Child processes are OUT OF SCOPE: a subprocess does not run
# this hook, so the tests that start one (test_refresher.py, test_stream_process.py) pass fake fetchers or a key path
# that does not exist. Known and accepted: the cheap name pre-check means a hard link to the key under another name
# gets past it.

import sys  # noqa: E402

REAL_GCP_KEY = (PROJECT_ROOT / "gcp-key.json").resolve()
_guard_armed = True  # armed from the start (collection, imports, higher-scoped fixtures); only the live tests disarm it


class RealGcpKeyTouched(AssertionError):
    pass


def _audit_open(event, args):
    if event != "open" or not _guard_armed or not args:
        return
    target = args[0]
    if isinstance(target, int):  # a file descriptor: nothing to match
        return
    try:
        name = os.fsdecode(target)
    except (TypeError, ValueError):
        return
    if not name.lower().endswith("gcp-key.json"):  # cheap pre-check: the hook runs for every open in the process
        return
    try:
        resolved = Path(name).resolve()
    except (OSError, ValueError):
        return
    if resolved == REAL_GCP_KEY:
        raise RealGcpKeyTouched("a test tried to open the real gcp-key.json (use a throwaway key under tmp_path)")


sys.addaudithook(_audit_open)


@pytest.fixture(autouse=True)
def _real_gcp_key_guard(request):
    """Arm the audit hook for every test except the live ones."""
    global _guard_armed
    _guard_armed = not request.node.get_closest_marker("live")
    yield
    _guard_armed = True


# --- stage 3 A2: no collector process may outlive the suite ---------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def _no_collector_outlives_the_suite():
    """Every collector a test starts goes through agents_a2_fixtures.start_collector and is stopped by its own handle in a
    finally. At the end of the session, any that is still running is stopped (by its pid, never by image name) and the
    session fails, so a leak is never silent."""
    yield
    module = sys.modules.get("agents_a2_fixtures")
    if module is None:
        return
    left = module.leftovers()
    for proc in module.STARTED:
        module.stop(proc)
    if left:
        pytest.fail(f"{len(left)} collector process(es) outlived their test and were stopped", pytrace=False)
