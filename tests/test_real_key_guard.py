"""The conftest guard that fails any test opening the real gcp-key.json.

The GCP usage source was removed in widget improvements W0 (2026-11-22), but the key file stays on disk (it is never
opened, moved or deleted), so the guard stays too. These tests moved here from the deleted tests/test_gcp_usage.py; the
google-auth way of opening the key went with it."""

import builtins
import io
import os
from pathlib import Path

import pytest

import conftest
from conftest import RealGcpKeyTouched

GUARDED_WAYS = {
    "builtins.open": lambda key: builtins.open(key, "rb"),
    "io.open": lambda key: io.open(key, "rb"),
    "os.open": lambda key: os.open(str(key), os.O_RDONLY),
    "Path.open": lambda key: key.open("rb"),
    "Path.read_bytes": lambda key: key.read_bytes(),
    "Path.read_text": lambda key: key.read_text(),
    "a path that resolves to the key": lambda key: open(str(key.parent / "sub" / ".." / key.name)),
}


@pytest.mark.parametrize("way", list(GUARDED_WAYS))
def test_the_audit_hook_guard_stops_every_way_of_opening_the_key_file(tmp_path, monkeypatch, way):
    # The hook reads conftest.REAL_GCP_KEY at call time, so it is pointed at a DECOY here: if the hook ever regressed,
    # this test would read a throwaway file, never the real key (no test names the real key as an open target).
    decoy = tmp_path / "gcp-key.json"
    decoy.write_bytes(b"{}")
    monkeypatch.setattr(conftest, "REAL_GCP_KEY", decoy.resolve())
    with pytest.raises(RealGcpKeyTouched):
        GUARDED_WAYS[way](decoy)
    other = tmp_path / "other" / "gcp-key.json"  # a different file of the same name is not the guarded key
    other.parent.mkdir()
    other.write_bytes(b"{}")
    assert other.read_bytes() == b"{}"


def test_the_guard_starts_armed_and_is_re_armed_after_every_test():
    import ast

    tree = ast.parse(Path(conftest.__file__).read_text(encoding="utf-8"))
    armed = [n for n in tree.body if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_guard_armed" for t in n.targets)]
    assert armed and isinstance(armed[0].value, ast.Constant) and armed[0].value.value is True  # armed at import and collection
    assert conftest._guard_armed is True  # (this test is not a live one)
