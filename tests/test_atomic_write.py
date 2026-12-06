"""5.3 FX1 item 2: one safe save (core/atomic_write.py) for the tools and the backend.

The contract: a temp file in the same folder, flushed and fsync'd, then os.replace; a refused replace (a Windows
sharing error) is tried again a few times; whatever fails, the old file stays as it was and no temp file is left;
`expect` refuses a file that changed since it was read; `harden` runs on the temp file before the replace. The moved
callers write exactly the bytes they wrote before. Temp folders only.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest
from helpers import ROOT

from core import atomic_write as aw
from tools import run_progress as rp

spec = importlib.util.spec_from_file_location("mutation_check_aw", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


def leftovers(folder: Path, keep: str) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name != keep)


@pytest.fixture
def no_pause(monkeypatch):
    monkeypatch.setattr(aw.time, "sleep", lambda s: None)


# --- the contract ----------------------------------------------------------------------------------------------------
def test_a_save_replaces_the_file_whole_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    aw.write_bytes(target, b"new content")
    assert target.read_bytes() == b"new content" and leftovers(tmp_path, "state.json") == []


def test_a_new_file_is_made_and_make_dirs_makes_its_folder(tmp_path):
    target = tmp_path / "a" / "b" / "f.bin"
    with pytest.raises(OSError):
        aw.write_bytes(target, b"x")  # no folder, no make_dirs: a plain error
    aw.write_bytes(target, b"x", make_dirs=True)
    assert target.read_bytes() == b"x"


def test_the_temp_file_is_beside_the_target_and_holds_the_new_bytes_when_the_replace_runs(tmp_path, monkeypatch):
    target = tmp_path / "f.json"
    seen = []
    real = os.replace

    def replace(src, dst):
        seen.append((Path(src).parent, Path(src).name, Path(src).read_bytes(), Path(dst)))
        real(src, dst)
    monkeypatch.setattr(aw.os, "replace", replace)
    aw.write_bytes(target, b"abc")
    assert seen == [(tmp_path, f"f.json.{os.getpid()}.tmp", b"abc", target)]
    aw.write_bytes(target, b"def", temp_suffix=".mc-tmp")
    assert seen[-1][1] == "f.json.mc-tmp"


def test_the_data_is_flushed_and_fsynced_before_the_replace(tmp_path, monkeypatch):
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(aw.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(aw.os, "replace", lambda s, d: (order.append("replace"), real_replace(s, d))[1])
    aw.write_bytes(tmp_path / "f", b"x")
    assert order == ["fsync", "replace"]


@pytest.mark.parametrize("fail_at", ["write", "replace"])
def test_a_failed_save_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch, no_pause, fail_at):
    target = tmp_path / "f.json"
    target.write_bytes(b"OLD")
    if fail_at == "write":
        monkeypatch.setattr(aw.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    else:
        monkeypatch.setattr(aw.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("held")))
    with pytest.raises(OSError):
        aw.write_bytes(target, b"NEW")
    assert target.read_bytes() == b"OLD" and leftovers(tmp_path, "f.json") == []


def test_a_refused_replace_is_tried_again_and_then_succeeds(tmp_path, monkeypatch):
    target = tmp_path / "f.json"
    tries, pauses = [], []
    real = os.replace

    def replace(src, dst):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("a reader holds it")
        real(src, dst)
    monkeypatch.setattr(aw.os, "replace", replace)
    monkeypatch.setattr(aw.time, "sleep", pauses.append)
    aw.write_bytes(target, b"x", tries=3, pause_s=0.01)
    assert target.read_bytes() == b"x" and len(tries) == 3 and pauses == [0.01, 0.01]


def test_the_retry_gives_up_after_its_tries_and_tries_once_with_tries_1(tmp_path, monkeypatch, no_pause):
    tries = []
    monkeypatch.setattr(aw.os, "replace", lambda s, d: (tries.append(1), (_ for _ in ()).throw(PermissionError()))[1])
    with pytest.raises(PermissionError):
        aw.write_bytes(tmp_path / "f", b"x", tries=4)
    assert len(tries) == 4
    tries.clear()
    with pytest.raises(PermissionError):
        aw.write_bytes(tmp_path / "f", b"x", tries=1)
    assert len(tries) == 1 and leftovers(tmp_path, "-") == []


def test_an_error_other_than_a_sharing_error_is_not_tried_again(tmp_path, monkeypatch, no_pause):
    tries = []
    monkeypatch.setattr(aw.os, "replace", lambda s, d: (tries.append(1), (_ for _ in ()).throw(OSError("bad")))[1])
    with pytest.raises(OSError):
        aw.write_bytes(tmp_path / "f", b"x", tries=3)
    assert len(tries) == 1


def test_an_expect_mismatch_writes_nothing_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "settings.json"
    target.write_bytes(b"changed by someone else")
    with pytest.raises(aw.Changed):
        aw.write_bytes(target, b"ours", expect=b"what we read")
    assert target.read_bytes() == b"changed by someone else" and leftovers(tmp_path, "settings.json") == []
    with pytest.raises(aw.Changed):  # a file that went away is a change too
        aw.write_bytes(tmp_path / "gone.json", b"ours", expect=b"what we read")
    assert not (tmp_path / "gone.json").exists()


def test_a_matching_expect_writes(tmp_path):
    target = tmp_path / "settings.json"
    target.write_bytes(b"what we read")
    aw.write_bytes(target, b"ours", expect=b"what we read")
    assert target.read_bytes() == b"ours"


def test_harden_runs_on_the_temp_file_before_the_replace_and_a_failure_stops_the_save(tmp_path):
    target = tmp_path / "f"
    target.write_bytes(b"OLD")
    hardened = []
    aw.write_bytes(target, b"x", harden=lambda p: hardened.append((p.name, p.read_bytes(), target.read_bytes())))
    assert hardened == [(f"f.{os.getpid()}.tmp", b"x", b"OLD")]

    def refuse(p):
        raise OSError("acl")
    with pytest.raises(OSError):
        aw.write_bytes(target, b"y", harden=refuse)
    assert target.read_bytes() == b"x" and leftovers(tmp_path, "f") == []


def test_private_replaces_a_stale_temp_file_and_creates_it_exclusively(tmp_path, monkeypatch):
    target = tmp_path / "f"
    (tmp_path / "f.mc-tmp").write_bytes(b"a crashed run's temp")
    opened = []
    real_open = os.open
    monkeypatch.setattr(aw.os, "open", lambda p, flags, mode=0o777: (opened.append((flags, mode)), real_open(p, flags, mode))[1])
    aw.write_bytes(target, b"x", private=True, temp_suffix=".mc-tmp")
    assert target.read_bytes() == b"x" and leftovers(tmp_path, "f") == []
    assert opened and opened[0][0] & os.O_EXCL and opened[0][1] == 0o600


def test_write_json_keeps_the_callers_formatting(tmp_path):
    target = tmp_path / "f.json"
    aw.write_json(target, {"a": [1, 2]}, separators=(",", ":"), newline="\n")
    assert target.read_bytes() == b'{"a":[1,2]}\n'
    aw.write_json(target, {"a": [1]}, indent=1, line_end="\r\n")
    assert target.read_bytes() == b'{\r\n "a": [\r\n  1\r\n ]\r\n}'
    aw.write_json(target, {"é": 1})
    assert target.read_bytes() == b'{"\\u00e9": 1}'  # ensure_ascii by default, as json.dumps


# --- the moved callers write what they wrote before ------------------------------------------------------------------
def test_the_progress_file_bytes_are_unchanged(tmp_path):
    path = tmp_path / ".mc" / "p.json"
    body = {"run": "r", "done": 3, "label": "naïve"}
    rp.write_atomic(path, body)  # makes its folder, as before
    assert path.read_bytes() == (json.dumps(body, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    assert leftovers(path.parent, "p.json") == []


def test_the_progress_write_is_tried_once_its_callers_retry_or_warn(tmp_path, monkeypatch):
    tries = []
    # os is one module: patching it here reaches the copy run_progress loads by path too
    monkeypatch.setattr(aw.os, "replace", lambda s, d: (tries.append(1), (_ for _ in ()).throw(PermissionError()))[1])
    with pytest.raises(OSError):
        rp.write_atomic(tmp_path / "p.json", {"a": 1})
    assert len(tries) == 1 and leftovers(tmp_path, "-") == []


def test_run_progress_loads_the_one_helper_by_its_path():
    module = rp.atomic_write_module()
    assert Path(module.__file__).resolve() == (ROOT / "core" / "atomic_write.py").resolve()
    assert rp.atomic_write_module() is module  # loaded once


def test_two_copies_of_run_progress_in_one_process_each_load_their_own_neighbour(tmp_path):
    """5.3 FX1 review: the helper is kept per source path, so a second copy of the tools (another checkout, a test's
    tool copy) never writes through the first copy's helper."""
    loaded = []
    for name in ("one", "two"):
        (tmp_path / name / "tools").mkdir(parents=True)
        (tmp_path / name / "core").mkdir()
        (tmp_path / name / "tools" / "run_progress.py").write_bytes((ROOT / "tools" / "run_progress.py").read_bytes())
        (tmp_path / name / "core" / "atomic_write.py").write_bytes(
            (ROOT / "core" / "atomic_write.py").read_bytes() + f"\nCOPY = {name!r}\n".encode())
        spec_ = importlib.util.spec_from_file_location(f"run_progress_{name}", tmp_path / name / "tools" / "run_progress.py")
        module = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(module)
        loaded.append(module.atomic_write_module())
    assert [m.COPY for m in loaded] == ["one", "two"]
    assert rp.atomic_write_module() not in loaded  # nor the checkout's own


def test_the_mutation_save_bytes_are_those_of_the_old_text_mode_write(tmp_path):
    target = tmp_path / "run.json"
    value = [{"label": "x", "outcome": "caught"}]
    mc.write_json_atomic(target, value)
    old = tmp_path / "old.json"
    old.write_text(json.dumps(value, indent=1), encoding="utf-8")  # what the tool wrote before 5.3 FX1
    assert target.read_bytes() == old.read_bytes()
    mc.write_json_atomic(target, value, indent=None)
    assert target.read_bytes() == json.dumps(value, separators=(",", ":")).encode()


def test_the_demo_deadlines_file_bytes_are_those_of_the_old_text_mode_write(tmp_path):
    from datetime import datetime

    from tools import demo_server
    path = demo_server.write_deadlines(tmp_path / "deadlines.txt", now=datetime(2026, 12, 4, 21, 0))
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    assert text.startswith("# Demo deadlines") and text.endswith(os.linesep)
    assert ("\r\n" in text) == (os.linesep == "\r\n")
    assert leftovers(tmp_path, "deadlines.txt") == []
