"""Public export fix round 5: the marks for tests that need what the public copy leaves out."""

import _needs
import pytest
from helpers import ROOT


def test_a_mark_skips_only_when_a_path_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(_needs, "ROOT", tmp_path)
    (tmp_path / "here.txt").write_text("x")
    assert _needs.missing("here.txt") == [] and _needs.missing("here.txt", "gone.txt") == ["gone.txt"]
    assert _needs.needs("here.txt", what="a file").args[0] is False
    mark = _needs.needs("here.txt", "gone.txt", what="the gone file")
    assert mark.args[0] is True and mark.kwargs["reason"] == "needs the gone file, which this copy leaves out"


def test_the_private_repository_has_everything_so_no_mark_skips():
    if not (ROOT / "main.py").exists():
        pytest.skip("a public copy: the private repository's own check")
    for mark in (_needs.needs_v1, _needs.needs_private_docs, _needs.needs_spikes, _needs.needs_private_gitignore):
        assert mark.args[0] is False, mark.kwargs["reason"]
    # the front end's setup-prompt drift guard skips without it (frontend/src/widgets/stages/setupPrompt.test.ts)
    assert (ROOT / "docs" / "dashboard-conventions.md").exists()
    from tools import public_export as pe

    assert pe.spare_pc()[1], "the spare PC's runner account (test_public_export's markers test skips without it)"


def test_the_gitignore_mark_matches_what_the_export_writes():
    from tools import public_export as pe

    trimmed = pe.trim_gitignore(b"x\n", {}).decode()
    assert trimmed.startswith("# Generic ignores (the public export")  # the text _needs.py looks for
