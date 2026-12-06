"""Marks for tests that need something the public copy leaves out (public export fix round 5).

One mechanism: a test that needs a path skips, with one plain reason, when the path is not there. In the private
repository every path exists, so nothing skips there (tests/test_needs.py pins that)."""

import pytest
from helpers import ROOT


def missing(*paths: str) -> list[str]:
    return [p for p in paths if not (ROOT / p).exists()]


def needs(*paths: str, what: str):
    """A skipif mark: skips when any of `paths` (relative to the repository root) is absent."""
    gone = missing(*paths)
    return pytest.mark.skipif(bool(gone), reason=f"needs {what}, which this copy leaves out")


needs_v1 = needs("main.py", "modules", what="the V1 app (main.py and modules/)")
needs_private_docs = needs("docs/progress.md", what="the project's own progress file (docs/)")
needs_spikes = needs("tools/spikes", what="the spike scripts (tools/spikes/)")


def _public_gitignore() -> bool:
    """The export trims .gitignore to generic lines and says so on its first line (tools/public_export.py)."""
    try:
        return (ROOT / ".gitignore").read_text(encoding="utf-8").startswith("# Generic ignores (the public export")
    except OSError:
        return False


needs_private_gitignore = pytest.mark.skipif(
    _public_gitignore(), reason="needs the project's own .gitignore, which this copy trims to generic lines")
