"""T-SAFE: the guard that protects the user's real deadlines.txt / deadlines_archive.txt during a test run.

Everything here uses tmp paths; the real files are never touched.
"""

import os
import sys
from pathlib import Path

import conftest
import children
import pytest
from conftest import guard_files, read_originals, restore_if_changed, snapshot_files

ROOT = Path(__file__).resolve().parent.parent
STAMP = "20261113-101500"


def two_files(tmp_path):
    first, second = tmp_path / "deadlines.txt", tmp_path / "deadlines_archive.txt"
    first.write_bytes(b"original one")
    second.write_bytes(b"original two")
    return first, second


def test_the_snapshot_detects_content_and_presence_changes(tmp_path):
    first, _ = two_files(tmp_path)
    missing = tmp_path / "missing.txt"
    before = snapshot_files([first, missing])
    assert before["missing.txt"] is None and before == snapshot_files([first, missing])
    first.write_bytes(b"two")
    assert snapshot_files([first])[first.name] != before[first.name]


def test_unchanged_files_are_left_alone_and_a_changed_one_is_backed_up_then_restored_atomically(tmp_path, monkeypatch):
    first, second = two_files(tmp_path)
    originals = read_originals((first, second))
    os.utime(first, ns=(10**9, 10**9))
    before = first.stat().st_mtime_ns
    assert restore_if_changed(originals, STAMP) == [] and first.stat().st_mtime_ns == before  # nothing touched
    first.write_bytes(b"a real edit made in Notepad")
    swaps, real_replace = [], os.replace
    monkeypatch.setattr(conftest.os, "replace", lambda s, d: swaps.append((Path(s).name, Path(d).name)) or real_replace(s, d))
    assert restore_if_changed(originals, STAMP) == [
        {"name": "deadlines.txt", "backup": f"deadlines.txt.tsafe-{STAMP}", "error": None}
    ]
    assert (tmp_path / f"deadlines.txt.tsafe-{STAMP}").read_bytes() == b"a real edit made in Notepad"
    assert first.read_bytes() == b"original one" and second.read_bytes() == b"original two"
    assert len(swaps) == 1 and swaps[0][1] == "deadlines.txt" and swaps[0][0].startswith(".tsafe-restore-")
    assert not list(tmp_path.glob(".tsafe-restore-*"))


def test_backup_names_do_not_collide(tmp_path):
    first, second = two_files(tmp_path)
    originals = read_originals((first, second))
    second.write_bytes(b"edit 1")
    restore_if_changed(originals, STAMP)
    second.write_bytes(b"edit 2")  # same second: must not overwrite the first backup
    results = restore_if_changed(originals, STAMP)
    assert results[0]["backup"] == f"deadlines_archive.txt.tsafe-{STAMP}-2"
    assert (tmp_path / f"deadlines_archive.txt.tsafe-{STAMP}").read_bytes() == b"edit 1"
    assert (tmp_path / f"deadlines_archive.txt.tsafe-{STAMP}-2").read_bytes() == b"edit 2"


def test_a_deleted_file_is_restored_and_a_new_file_is_backed_up_then_removed(tmp_path):
    first, new = tmp_path / "deadlines.txt", tmp_path / "deadlines_archive.txt"
    first.write_bytes(b"keep me")
    originals = read_originals((first, new))
    assert originals == {first: b"keep me", new: None}
    first.unlink()
    new.write_bytes(b"appeared during the run")
    results = restore_if_changed(originals, STAMP)
    assert {r["name"]: r["backup"] for r in results} == {
        "deadlines.txt": None, "deadlines_archive.txt": f"deadlines_archive.txt.tsafe-{STAMP}",
    }
    assert first.read_bytes() == b"keep me" and not new.exists()
    assert (tmp_path / f"deadlines_archive.txt.tsafe-{STAMP}").read_bytes() == b"appeared during the run"


def test_one_files_failure_does_not_skip_the_other_and_a_failed_backup_leaves_its_file_alone(tmp_path, monkeypatch):
    first, second = two_files(tmp_path)
    originals = read_originals((first, second))
    first.write_bytes(b"edit one")
    second.write_bytes(b"edit two")
    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(dst).name == "deadlines.txt":
            raise PermissionError("locked")
        return real_replace(src, dst)

    with monkeypatch.context() as patched:
        patched.setattr(conftest.os, "replace", failing_replace)
        results = {r["name"]: r for r in restore_if_changed(originals, STAMP)}
    assert results["deadlines.txt"]["error"] == "PermissionError"
    assert results["deadlines.txt"]["backup"] == f"deadlines.txt.tsafe-{STAMP}"  # the edit is safe either way
    assert results["deadlines_archive.txt"]["error"] is None and second.read_bytes() == b"original two"
    assert first.read_bytes() == b"edit one" and not list(tmp_path.glob(".tsafe-restore-*"))
    real_write = Path.write_bytes

    def no_backups(self, data):
        if ".tsafe-" in self.name:
            raise OSError("disk full")
        return real_write(self, data)

    first.write_bytes(b"precious edit")
    monkeypatch.setattr(Path, "write_bytes", no_backups)
    (result,) = restore_if_changed({first: b"original one"}, "20261113-111500")
    assert result["error"] == "OSError" and result["backup"] is None
    monkeypatch.undo()
    assert first.read_bytes() == b"precious edit"  # no backup, so no restore: nothing is ever lost


def test_the_session_guard_restores_saves_a_backup_and_then_fails_naming_it(tmp_path):
    first, second = two_files(tmp_path)
    guard = guard_files((first, second))
    next(guard)
    first.write_bytes(b"changed during the run")
    with pytest.raises(pytest.fail.Exception) as info:
        next(guard)
    backups = sorted(p.name for p in tmp_path.glob("deadlines.txt.tsafe-*"))
    assert len(backups) == 1 and backups[0] in str(info.value) and "original restored" in str(info.value)
    assert first.read_bytes() == b"original one"


@pytest.mark.parametrize("change", ["nothing", "modified-time-only"])
def test_the_session_guard_is_silent_unless_something_changed_even_just_a_modified_time(tmp_path, change):
    first, second = two_files(tmp_path)
    guard = guard_files((first, second))
    next(guard)
    if change == "modified-time-only":
        os.utime(first, ns=(1, 1))  # same bytes, new mtime
        with pytest.raises(pytest.fail.Exception, match="modified time changed"):
            next(guard)
    else:
        with pytest.raises(StopIteration):
            next(guard)


def test_the_prune_env_var_is_scrubbed_by_the_autouse_fixture():
    assert "DASHBOARD_V2_PRUNE" not in os.environ


def test_a_shell_prune_setting_cannot_leak_into_tests():
    env = {**os.environ, "DASHBOARD_V2_PRUNE": "1"}
    result = children.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-cov",
         "tests/test_tsafe.py::test_the_prune_env_var_is_scrubbed_by_the_autouse_fixture"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout[-400:]
