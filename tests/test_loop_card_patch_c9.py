"""Stage 5.1 loop improvements (docs/briefs/s5-loop-improvements.md), item 2: the approval card shows the changed rules.

`LoopWiring.detail()` serves `card["patch"]`: the harness diff of the candidate against the ACTIVE version at the time of
the request (`git diff <active> <candidate> -- harness/`), cut at 400 lines or 32 KB, cached per (active, candidate)
commit pair, and only with privacy "off" (null under "semi" and "full"). Real git on temp repositories; the loop is
driven with fakes (a played proposer, the template's fake model).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import children

from core.agents import loop_wiring as W, loops
from loop_wiring_harness import LH, add_rule, commit, git

pytestmark = pytest.mark.timeout(240)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


def raw_git_diff(repo: Path, a: str, b: str) -> str:
    """git's own answer, unstripped (the harness's git() helper strips the output)."""
    return children.run(["git", "-C", str(repo), "diff", a, b, "--", "harness/"], capture_output=True,
                          check=True).stdout.decode("utf-8")  # bytes: a CRLF in the rules stays a CRLF


def two_commit_repo(tmp_path: Path, after: dict) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    first = commit(repo, {"harness/rules.md": "rule: add\nkeep\n", "outside.txt": "a\n"})
    second = commit(repo, after)
    return repo, first, second


def test_the_patch_is_gits_own_diff_of_harness_for_a_two_commit_repo(tmp_path):
    repo, a, b = two_commit_repo(tmp_path, {"harness/rules.md": "rule: sub\nkeep\n", "harness/new.md": "rule: mul\n",
                                            "outside.txt": "b\n"})
    text, cut = W.harness_diff(loops.LoopGitRunner(), repo, a, b, W.MAX_PATCH_LINES, W.MAX_PATCH_BYTES)
    assert text == raw_git_diff(repo, a, b) and not cut
    assert "-rule: add" in text and "+rule: sub" in text and "+rule: mul" in text and "outside.txt" not in text


def test_the_patch_is_cut_at_400_lines_or_32_kb(tmp_path):
    repo, a, b = two_commit_repo(tmp_path, {"harness/long.md": "".join(f"rule {i}\n" for i in range(600))})
    text, cut = W.harness_diff(loops.LoopGitRunner(), repo, a, b, W.MAX_PATCH_LINES, W.MAX_PATCH_BYTES)
    full = raw_git_diff(repo, a, b)
    assert cut and text.count("\n") == 400 == W.MAX_PATCH_LINES and full.startswith(text)
    wide = tmp_path / "wide"
    wide.mkdir()
    repo2, a2, b2 = two_commit_repo(wide, {"harness/wide.md": "".join("w" * 999 + "\n" for _ in range(60))})
    text2, cut2 = W.harness_diff(loops.LoopGitRunner(), repo2, a2, b2, W.MAX_PATCH_LINES, W.MAX_PATCH_BYTES)
    assert cut2 and len(text2.encode()) <= 32 * 1024 == W.MAX_PATCH_BYTES and raw_git_diff(repo2, a2, b2).startswith(text2)
    assert text2.endswith("\n")  # whole lines only


class CountingGit:
    """The loop git runner, counting the diff calls (the cache's check)."""

    def __init__(self, inner):
        self.inner, self.diffs = inner, 0

    def __call__(self, cwd, args, **kw):
        if "diff" in args and "--no-ext-diff" in args:
            self.diffs += 1
        return self.inner(cwd, args, **kw)


def card_loop(tmp_path):
    """Version 2 (a sub rule plus a file outside harness/) is turned down at scope; version 3, built on version 1 too
    (sub and mul rules), gets the card. The active version is 1, the card's parent."""
    h = LH(tmp_path)
    plays = iter([add_rule("sub", extra={"outside.txt": "x"}), add_rule("sub", "mul")])
    run_id = h.start_loop(iterations=2, plateau=3)
    h.drive(run_id, propose=lambda h_, s: next(plays)(h_, s))
    run = h.run(run_id)
    assert run.runner.pending_card()["version"] == 3 and run.runner.s["active"] == 1
    assert run.runner.s["versions"]["2"]["status"] == "turned_down"
    return h, run_id, run


def test_the_card_carries_the_patch_against_the_active_version_only_with_privacy_off(tmp_path, monkeypatch):
    h, run_id, run = card_loop(tmp_path)
    counting = CountingGit(h.wiring.loop_git)
    h.wiring.loop_git = counting
    versions = run.runner.s["versions"]
    v1, v2, v3 = (versions[str(n)]["commit"] for n in (1, 2, 3))
    detail = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    card = detail["card"]
    assert card["version"] == 3 and card["parent"] == 1
    assert card["patch"] == {"text": raw_git_diff(h.loop, v1, v3), "cut": False, "against_version": 1}
    assert "+rule: sub" in card["patch"]["text"] and "+rule: mul" in card["patch"]["text"]
    assert card["diff"] == run.meta["diffs"][v3]  # the diff stats stay as they were
    # cached per (active, candidate): a second read runs no git
    assert counting.diffs == 1
    assert h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"] == card["patch"]
    assert counting.diffs == 1
    # under privacy: null, and no git at all
    for privacy in ("semi", "full"):
        assert h.wiring.detail({"run_id": run_id, "privacy": privacy})["card"]["patch"] is None
    assert h.wiring.detail({"run_id": run_id})["card"]["patch"] is None  # the default is "full"
    assert counting.diffs == 1
    # the active version moves away from the card's parent (here the runner's state is set by hand, to version 2):
    # the request after it gets the diff against the new active version, a new cache pair
    monkeypatch.setitem(run.runner.s, "active", 2)
    moved = h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"]
    against_v2 = raw_git_diff(h.loop, v2, v3)
    assert against_v2 != card["patch"]["text"]
    assert moved == {"text": against_v2, "cut": False, "against_version": 2} and counting.diffs == 2
    monkeypatch.setitem(run.runner.s, "active", 1)
    assert h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"] == card["patch"]
    assert counting.diffs == 2  # the first pair is still cached
    # cut at the caps, flagged
    h.wiring._patches.clear()
    monkeypatch.setattr(W, "MAX_PATCH_LINES", 3)
    cut = h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"]
    assert cut["cut"] is True and cut["text"].count("\n") == 3 and card["patch"]["text"].startswith(cut["text"])


def test_a_patch_git_could_not_give_is_null_and_not_cached(tmp_path):
    h, run_id, _run = card_loop(tmp_path)
    real = h.wiring.loop_git
    h.wiring.loop_git = lambda cwd, args, **kw: loops.LoopGitResult(128) if "diff" in args else real(cwd, args, **kw)
    assert h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"] is None
    h.wiring.loop_git = real
    assert h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]["patch"]["against_version"] == 1


def test_the_patch_cache_is_bounded():
    cache = W.PatchCache(limit=3)
    for i in range(5):
        cache.put((str(i), "c"), {"text": str(i), "cut": False})
    assert len(cache) == 3 and cache.get(("0", "c")) is None and cache.get(("4", "c")) == {"text": "4", "cut": False}
    cache.get(("2", "c"))  # a read keeps an entry
    cache.put(("5", "c"), {"text": "5", "cut": False})
    assert cache.get(("2", "c")) is not None and cache.get(("3", "c")) is None
    assert W.MAX_PATCHES_CACHED == 32


# --- the server's re-check lets the card's diff through (it used to refuse it: a waiting card at privacy off could not
# be shown, "This loop could not be loaded"). ------------------------------------------------------------------------------
from core.agents import api as agents_api  # noqa: E402


def _served(body, action="detail"):
    return agents_api.loop_reply(agents_api.CollectorAnswer("ok", {"ok": True, **body}, 200), action)


def test_a_real_card_with_its_patch_passes_the_servers_recheck_intact(tmp_path):
    h, run_id, _run = card_loop(tmp_path)
    detail = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert "\n" in detail["card"]["patch"]["text"]
    status, served = _served(detail)
    assert status == 200 and served["card"]["patch"] == detail["card"]["patch"]
    assert served == detail  # nothing else changed on the way


def _card(text):
    return {"id": "r1:card1", "patch": {"text": text, "cut": False, "against_version": 1}}


def test_the_patch_rule_tabs_and_line_breaks_yes_other_control_characters_and_oversize_no():
    ok = "--- a/harness/r.md\r\n+++ b/harness/r.md\n@@ -1 +1 @@\n-\told\n+new\n"
    assert _served({"card": _card(ok), "superseded": [_card(ok), {"id": "r1:card0", "patch": None}]})[0] == 200
    assert _served({"card": _card("x" * agents_api.LOOP_PATCH_MAX)})[0] == 200
    for bad in ("a\x00b", "a\x1bb", "a\x7fb", "x" * (agents_api.LOOP_PATCH_MAX + 1)):
        assert _served({"card": _card(bad)})[0] == 502
        assert _served({"card": None, "superseded": [_card(bad)]})[0] == 502


def test_only_the_cards_patch_text_is_exempt_every_other_string_keeps_the_600_char_one_line_rule():
    assert _served({"card": _card("ok"), "feed": [{"text": "two\nlines"}]})[0] == 502
    assert _served({"card": {"id": "r1:card1", "note": "a\nb", "patch": None}})[0] == 502
    assert _served({"patch": {"text": "a\nb"}})[0] == 502  # a patch anywhere else is not a card's
    assert _served({"card": _card("ok") | {"extra": "y" * 601}})[0] == 502
    for action in ("options", "pin", "lineage", "timeline"):  # only detail carries cards
        assert _served({"card": _card("ok")}, action)[0] == 200 and _served({"card": _card("a\nb")}, action)[0] == 502
