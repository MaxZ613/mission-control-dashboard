"""5.2 D3: the trust line for promotion (docs/briefs/s5-2-d3-states.md; plan §13 and §14).

An agent, or a launch request an agent sends, can never ask for a go-live, a revert or a shadow start: the request schema
holds exactly its nine names, the only nonces a launch or a request approval asks for are launch nonces, and the
challenge route issues only enrolment and removal nonces. Every promotion purpose is its own (no cross-purpose replay,
single-use nonces, a pool per purpose), and the Python, Rust and app lists of purposes agree.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from core.agents import launcher
from core.agents import loop_wiring as W
from core.agents import presence as P

ROOT = Path(__file__).resolve().parent.parent
PROMOTIONS = ("mc-golive-v1", "mc-revert-v1", "mc-shadow-v1", "mc-ab-v1", "mc-card-v1")
FP = "a" * 64


def test_the_request_schema_is_exactly_its_nine_names():
    assert launcher.REQUEST_KEYS == frozenset({"template", "repo", "brief", "slot", "model", "parent_launch",
                                               "claimed_session", "job", "params"})
    assert launcher.REQUEST_PREPARE_KEYS == frozenset({"request_id", "privacy"})


@pytest.mark.parametrize("extra", [
    {"action": "go_live"}, {"purpose": "mc-golive-v1"}, {"target": f"{'1' * 40}:none"}, {"revert": True},
    {"shadow": {"items": 5}}, {"promote": "go_live"}, {"card_id": "r:card1", "decision": "approve"},
])
def test_a_launch_request_naming_a_promotion_is_refused(tmp_path, extra):
    from loop_wiring_harness import LH
    h = LH(tmp_path)
    status, body = h.launcher.request_launch({"template": "loop-run", "repo": "loop", **extra})
    assert (status, body) == (400, {"error": "bad request"})


def issue_calls(path: Path) -> list[str]:
    """The purpose argument of every `.issue(...)` call in a module, as source text."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [ast.unparse(node.args[0]) for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "issue"
            and node.args]


def test_only_the_loop_wiring_issues_promotion_nonces_and_launches_issue_only_launch_ones():
    # the launcher (launches, request approvals, settings): its own two purposes only
    assert set(issue_calls(ROOT / "core" / "agents" / "launcher.py")) <= {"PURPOSE", "SETTINGS_PURPOSE", "purpose"}
    assert launcher.PURPOSE == P.LAUNCH and launcher.SETTINGS_PURPOSE == P.SETTINGS
    # (the one `purpose` there is the presence wrapper passing its caller's on)
    # the loop wiring: a loop launch, a card under the card's purpose, a promotion under its action's
    # (5.2 D5: and an A/B under its own purpose, AB_PURPOSE)
    assert sorted(issue_calls(ROOT / "core" / "agents" / "loop_wiring.py")) == ["AB_PURPOSE", "CARD_PURPOSE", "L.PURPOSE",
                                                                                "purpose"]
    assert W.PROMOTE_PURPOSE == {"go_live": P.GOLIVE, "revert": P.REVERT, "shadow": P.SHADOW}
    assert W.AB_PURPOSE == P.AB and P.AB not in W.PROMOTE_PURPOSE.values() and P.AB != W.CARD_PURPOSE
    for module in ("api.py", "collector.py", "lineage.py", "loop_runner.py", "loop_gates.py", "loops.py"):
        assert not [c for c in issue_calls(ROOT / "core" / "agents" / module) if "PURPOSE" in c or "mc-" in c], module


@pytest.mark.parametrize("purpose", [*PROMOTIONS, "mc-launch-v1", "mc-settings-v1", "mc-approve-v1"])
def test_the_challenge_route_never_issues_any_other_purpose(purpose):
    assert P.challenge_shape({"purpose": purpose, "bind": FP}) is False
    assert P.challenge_shape({"purpose": P.ENROL, "bind": FP}) == {"purpose": P.ENROL, "bind": FP}
    assert P.CHALLENGE_PURPOSES == (P.ENROL, P.REMOVE)


def test_a_nonce_is_good_once_for_its_own_purpose_and_bind_only():
    bind = "8e1f9a0b-0000-4000-8000-0000000000d3"
    for issued in PROMOTIONS:
        for other in (*PROMOTIONS, P.LAUNCH):
            if other == issued:
                continue
            c = P.Challenges()
            nonce = c.issue(issued, bind)
            assert c.consume(other, bind, nonce) is False  # another purpose: refused, and the nonce is gone
            assert c.consume(issued, bind, nonce) is False
        c = P.Challenges()
        nonce = c.issue(issued, bind)
        assert c.consume(issued, "8e1f9a0b-0000-4000-8000-0000000000d4", nonce) is False  # another bind
        nonce = c.issue(issued, bind)
        assert c.consume(issued, bind, nonce) is True and c.consume(issued, bind, nonce) is False  # once


def test_each_promotion_purpose_has_its_own_pool():
    c = P.Challenges(cap=2)
    for i in range(2):
        assert c.issue(P.GOLIVE, f"00000000-0000-4000-8000-00000000000{i}") is not None
    assert c.issue(P.GOLIVE, "00000000-0000-4000-8000-000000000009") is None  # full for go-live...
    for purpose in (P.REVERT, P.SHADOW, P.CARD, P.LAUNCH):
        assert c.issue(purpose, "00000000-0000-4000-8000-000000000009") is not None  # ...never for the others


def test_a_signature_covers_its_purpose_so_no_purpose_can_stand_in_for_another():
    signed = {p: P.signed_data(p, b"id\0nonce\0" + b"a" * 64) for p in PROMOTIONS}
    assert len(set(signed.values())) == len(PROMOTIONS)
    assert all(v.startswith(p.encode() + b"\0") for p, v in signed.items())
    for p in PROMOTIONS:
        assert p in P.PURPOSES and p not in P.CHALLENGE_PURPOSES and p not in P.RESERVED_PURPOSES


# --- the three lists agree ---------------------------------------------------------------------------------------------
def rust_list(name: str) -> set[str]:
    path = ROOT / "frontend" / "src-tauri" / "src" / "presence.rs"
    if not path.is_file():
        pytest.skip("the app's Rust is not in this checkout")
    match = re.search(rf"pub const {name}: \[&str; (\d+)\] = \[(.*?)\];", path.read_text(encoding="utf-8"), re.S)
    assert match, name
    values = re.findall(r'"([^"]+)"', match.group(2))
    assert len(values) == int(match.group(1))
    return set(values)


def ts_purposes() -> set[str]:
    path = ROOT / "frontend" / "src" / "security" / "presenceSigner.ts"
    if not path.is_file():
        pytest.skip("the app's TypeScript is not in this checkout")
    text = path.read_text(encoding="utf-8")
    union = re.search(r"export type PresencePurpose =(.*?);", text, re.S).group(1)
    promotions = re.search(r"export const PROMOTION_PURPOSES = \[(.*?)\] as const;", text, re.S).group(1)
    return set(re.findall(r'"([^"]+)"', union)) | set(re.findall(r'"([^"]+)"', promotions))


def test_python_rust_and_the_app_sign_for_the_same_purposes():
    assert rust_list("PURPOSES") == set(P.PURPOSES) == ts_purposes()
    assert set(PROMOTIONS) <= rust_list("HASH_BOUND_PURPOSES")
    assert rust_list("HASH_BOUND_PURPOSES") == {P.LAUNCH, P.SETTINGS, *PROMOTIONS}
    assert rust_list("RESERVED_PURPOSES") == set(P.RESERVED_PURPOSES)
