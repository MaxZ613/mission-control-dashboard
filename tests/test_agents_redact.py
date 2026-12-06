"""Redaction: each rule, false positives, and property tests that planted secrets never survive."""

import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from core.agents import redact
from core.agents.redact import REPLACEMENT, VERSION, contains_secret, entropy, redact as run_redact

SECRETS = {
    "pem block": "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj" "34GkxFhD90vcNLYL" "InFEX6Ppy1tPf9Cn" "zj4p4WGeKLs1Pt8Qu\n--" "---END RSA PRIVATE KEY-----",
    "pem header only": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    "pem unterminated": "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgk" "qhkiG9w0BAQEFAASC",
    "jwt": "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uh" "bUJU1p1r_wW1gFWFOEjXk",
    "sk": "sk" "-abcdefghijklmnopqrstuvwx",
    "sk-ant": "sk" + "-ant-api03-AbCdE" "fGhIjKlMnOpQrStUv",
    "google": "AI" + "zaSyA1234567890abc" "defghijklmnopqrstuv",
    "github ghp": "gh" + "p_abcdefghijklmnopq" "rstuvwxyz0123456789",
    "github pat": "gi" + "thub_pat_11ABCDEFG0ab" "cdefghijkl_mnopqrstuv",
    "slack": "xo" + "xb-1234567890-abcdefghij",
    "aws akia": "AK" + "IAIOSFODNN7EXAMPLE",
    "aws asia": "AS" "IAIOSFODNN7EXAMPLE",
    "bearer": "Be" "arer abcdefghijkl.mnop-qrst",
    "be" "arer lowercase": "be" "arer abcdefghijklmn",
    "password eq": "password=hunter2hunter2",
    "password colon quoted": '"password": "hunter2"',
    "passwd": "passwd: s3cr3t",
    "secret suffix": "client_secret_key=abc123",
    "api key": "api_key=ABCD1234",
    "token": "token: abcdefg",
    "authorization": "Authorization: Basic dXNlcjpwYXNz",
    "email": "someone.name+tag" "@example-domain.co.uk",
    "hex": "9f86d081884c7d65" "9a2feaa0c55ad015" "a3bf4f1b2b0b822c" "d15d6c15b0f00a08",
    "base64": "Zm9vYmFyQ0FOQVJZQmFzZTY0U2Vj" "cmV0S2V5VmFsdWUxMjM0NTY3ODkw",
}


@pytest.mark.parametrize("name", sorted(SECRETS))
def test_each_rule_removes_its_secret_and_counts_a_hit(name):
    secret = SECRETS[name]
    clean, hits = run_redact(f"before {secret} after")
    assert hits >= 1 and REPLACEMENT in clean
    core = secret.split()[-1] if " " in secret and name not in ("pem block", "pem unterminated") else secret
    tail = core[-12:]
    assert tail not in clean and secret not in clean
    assert clean.startswith("before ")


def test_a_secret_glued_to_other_letters_is_still_removed_for_the_prefix_rules():
    for secret in ("sk" "-abcdefghijklmnopqrstuvwx", "AI" + "zaSyA1234567890abc" "defghijklmnopqrstuv",
                   "gh" + "p_abcdefghijklmnopq" "rstuvwxyz0123456789", "AK" + "IAIOSFODNN7EXAMPLE", "xo" + "xb-1234567890-abcdefghij",
                   "someone@example.com"):
        clean, hits = run_redact("xx" + secret + "yy")
        assert hits >= 1 and secret[:10] not in clean


def test_hex_inside_a_longer_word_run_is_caught_by_the_token_rule_only_when_random_enough():
    assert run_redact("0" * 40) == ("0" * 40, 0)  # no entropy: not a key
    assert run_redact("abcabcabcabcabcabcabcabcabcabcabcabc")[1] == 0  # low entropy


@pytest.mark.parametrize("text", [
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5[1m]", "gemini-3.1-pro-preview", "gemini-3.5-flash-lite",
    "Bash", "Read", "Edit", "mcp__server__tool_name", "mcp__claude_ai_Google_Drive__search_files",
    "end_turn", "tool_use", "stop_sequence", "permission prompt", "input needed", "claude-desktop",
    "2.1.321", "subscription", "general-purpose", "automode-blocked", "permission-rule", "userSettings",
    "toolu_01ABCDEFGHIJKLMNOPQRSTUV", "msg_01XYZabcdefghijklmnopqr", "req_011CTrabcdefghijklmnopq",
    "3f2504e0-4f89-41d3-9a0c-0305e82c3301", "task-force", "the quick brown fox", "", "x",
])
def test_normal_metadata_is_not_redacted(text):
    assert run_redact(text) == (text, 0)
    assert not contains_secret(text)


def test_ruleset_version_is_exported_and_a_string():
    assert VERSION == "1" and redact.REPLACEMENT == "[redacted]"


def test_matching_sees_through_zero_width_characters_and_full_width_letters():
    split = "sk" "-abcdef​ghijklmnop‍qrstuvwx"
    assert run_redact(split)[1] == 1
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if c.isascii() and c.isalnum() else c for c in "sk" "-abcdefghijklmnopqrstu")
    assert run_redact(fullwidth)[1] == 1
    assert run_redact("user@exam​ple.com")[1] == 1


def test_the_replacement_is_not_itself_a_secret_and_redaction_is_idempotent():
    text = " ".join(v for k, v in SECRETS.items() if k not in ("pem unterminated", "pem header only"))  # a BEGIN with no END swallows the rest, by design
    once, hits = run_redact(text)
    assert hits > 5 and run_redact(once) == (once, 0)


def test_entropy_helper():
    assert entropy("") == 0.0 and entropy("aaaa") == 0.0
    assert entropy("abcd") == pytest.approx(2.0)


def test_redacting_a_huge_string_is_linear_enough():
    text = ("a-b-c " * 20000) + "-----BEGIN" + "x" * 50000 + ("@" * 30000)
    redact.redact(text)  # must return (no catastrophic backtracking); the pytest timeout would fail a hang


# --- property tests: a planted secret never survives, whatever surrounds it -------------------------------------------
ALNUM = string.ascii_letters + string.digits
SEPARATORS = st.sampled_from(list(" \n\t,;()[]{}\"'<>|"))
ARBITRARY = st.text(max_size=40)


def _entropy_at_least(bits):
    return lambda s: entropy(s) >= bits


SECRET_STRATEGIES = {
    "sk": st.text(alphabet=ALNUM + "_-", min_size=16, max_size=60).map(lambda s: "sk-" + s),
    "google": st.text(alphabet=ALNUM + "_-", min_size=30, max_size=50).map(lambda s: "AIza" + s),
    "github": st.text(alphabet=ALNUM, min_size=20, max_size=60).map(lambda s: "ghp_" + s),
    "slack": st.text(alphabet=string.digits + string.ascii_lowercase + "-", min_size=8, max_size=40).map(lambda s: "xoxb-" + s),
    "aws": st.text(alphabet=string.ascii_uppercase + string.digits, min_size=16, max_size=16).map(lambda s: "AKIA" + s),
    "jwt": st.tuples(*[st.text(alphabet=ALNUM + "_-", min_size=8, max_size=30)] * 3).map(lambda t: "eyJ" + ".".join(t)),
    "bearer": st.text(alphabet=ALNUM + "._~+/=-", min_size=8, max_size=40).map(lambda s: "Bearer " + s),
    "password": st.text(alphabet=ALNUM + "!#$%^&*", min_size=1, max_size=30).map(lambda s: "password=" + s),
    "email": st.tuples(st.text(alphabet=ALNUM + "._", min_size=1, max_size=15),
                       st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=10)).map(lambda t: f"{t[0]}@{t[1]}.com"),
    "pem": st.sampled_from(["RSA PRIVATE KEY", "PRIVATE KEY", "OPENSSH PRIVATE KEY", "EC PRIVATE KEY"]).map(
        lambda k: f"-----BEGIN {k}-----"),
    "hex": st.text(alphabet="0123456789abcdef", min_size=32, max_size=80).filter(_entropy_at_least(3.2)),
    "base64": st.text(alphabet=ALNUM + "+/", min_size=32, max_size=80).filter(
        lambda s: entropy(s) >= 4.4 and any(c.isdigit() for c in s) and any(c.isalpha() for c in s)),
}
# keyed rules must work even when glued to arbitrary text; the generic entropy rules need the key to be delimited
GLUED = ("sk", "google", "github", "slack", "aws", "jwt", "email", "pem")


@pytest.mark.parametrize("name", sorted(SECRET_STRATEGIES))
def test_property_a_delimited_secret_never_survives(name):
    @settings(max_examples=60, deadline=None)
    @given(SECRET_STRATEGIES[name], ARBITRARY, SEPARATORS, ARBITRARY, SEPARATORS)
    def check(secret, prefix, sep1, suffix, sep2):
        clean, hits = run_redact(f"{prefix}{sep1}{secret}{sep2}{suffix}")
        assert hits >= 1
        assert secret not in clean

    check()


@pytest.mark.parametrize("name", GLUED)
def test_property_a_keyed_secret_glued_to_arbitrary_text_never_survives(name):
    @settings(max_examples=60, deadline=None)
    @given(SECRET_STRATEGIES[name], ARBITRARY, ARBITRARY)
    def check(secret, prefix, suffix):
        clean, hits = run_redact(prefix + secret + suffix)
        assert hits >= 1
        assert secret not in clean

    check()


@settings(max_examples=100, deadline=None)
@given(st.text())
def test_property_redaction_never_raises_and_never_grows_the_hit_count_on_its_own_output(text):
    clean, hits = run_redact(text)
    assert isinstance(clean, str) and hits >= 0
    assert run_redact(clean)[1] == 0


@pytest.mark.parametrize("secret", [
    "sk-" + "a" * 24, "AIza" + "a" * 35, "ghp_" + "a" * 36, "github_pat_" + "a" * 30, "xoxb-" + "1" * 10, "AKIA" + "A" * 16,
    "ASIA" + "B" * 16, "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 5, "-----BEGIN " + "PRIVATE KEY-----",
])
def test_each_prefix_rule_works_on_its_own_even_when_the_generic_entropy_rule_would_not_fire(secret):
    assert run_redact(secret) == (REPLACEMENT, 1)


def test_a_hex_key_glued_to_a_prefix_is_found_by_the_hex_run_rule():
    clean, hits = run_redact("msg_" + "9f86d081884c7d65" "9a2feaa0c55ad015" "a3bf4f1b2b0b822c" "d15d6c15b0f00a08")
    assert hits == 1 and clean == "msg_" + REPLACEMENT


def test_the_unterminated_pem_body_is_swallowed_to_the_end():
    clean, hits = run_redact("a --" "---BEGIN CERTIFICATE-----\nMIIB\nabc")
    assert (clean, hits) == ("a " + REPLACEMENT, 1)
