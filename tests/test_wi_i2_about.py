"""wi-i2: a saved job's and the stage-end script's optional `about` sentence (docs/briefs/wi-i2-job-about.md).

The parse rule (shared by core/agents/jobs.py and core/agents/stage_checks.py) as a table, every built-in template's
sentence, and the `About: <sentence>` line right after the title line in the soak's, the restart's and the stage-end
checks' Hello summaries, through the real launcher over temp git repos (C1a's, C2's and B8b's harnesses): the string the
proof signs holds the line, and a proof over the summary without it is refused."""
import json
import re
from pathlib import Path

import pytest

from core.agents import jobs, launcher, stage_checks
from tests.test_agents_b7 import ALICE, _temp_home  # noqa: F401  (B7's autouse temp home)
from tests.test_agents_b8b import checks_body, dh, passed_review
from tests.test_agents_b8c import on
from tests.test_jobs_c1a_launcher import commit as job_commit, jh, job_ask, port_finder, prepare as job_prepare
from tests.test_restart_c2_launcher import commit as restart_commit, prepare as restart_prepare, rh_harness

pytestmark = pytest.mark.timeout(120)  # real git launches (process starts on this PC sometimes stall)

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "pipeline-templates" / "jobs"
CHECKS = ROOT / "pipeline-templates" / "stage-end-checks.json"
BUILTIN_JOBS = ("soak", "restart-collector", "full-tests")
JOB_REFUSAL = f"The job's about is not {stage_checks.ABOUT_RULE}."
SCRIPT_REFUSAL = f"The template's about is not {stage_checks.ABOUT_RULE}."


class Refused(Exception):
    pass


def refuse(message):
    return Refused(message)


def doc_of(path: Path) -> dict:
    return json.loads(path.read_bytes())


def parse_job(doc: dict, job_id: str = "soak"):
    raw = json.dumps(doc).encode()
    return jobs.parse_job_template(doc, raw, job_id, refuse, own=True)


def parse_script(doc: dict):
    raw = json.dumps(doc).encode()
    return stage_checks.parse_script_template(doc, raw, stage_checks.CHECKS_ID, refuse)


def with_about(doc: dict, about=None, *, drop=False) -> dict:
    doc = dict(doc)
    if drop:
        doc.pop("about", None)
    else:
        doc["about"] = about
    return doc


# --- the rule, as a table: (about, accepted) -------------------------------------------------------------------------------
OK_160 = "A" + "b" * 159
CASES = [
    ("Runs the tests.", True),
    ("Watches the board for 5 minutes; records counts, CPU % and RAM only (pass/fail + timings)!", True),
    ("Does it start an agent? No, it starts none: it only reads.", True),  # a colon after a comma: no key look
    ("1 sentence", True),  # a digit may lead
    (OK_160, True),  # 160 characters
    (OK_160 + "c", False),  # 161
    ("", False),  # empty
    (None, False), (42, False), (True, False), (["Runs the tests."], False), ({"a": "b"}, False),  # not a string
    ("Runs the tests.\nTemplate source: HEAD", False),  # a newline (a second summary line)
    ("Runs the tests.\n", False), ("Runs\rthe tests", False), ("Runs\tthe tests", False),
    ("Runs\x00the tests", False), ("Runs\x7fthe tests", False),  # control characters
    (" Runs the tests.", False), ("  Decision: approve", False),  # a leading space (an indented row)
    ("Decision: approve", False), ("Environment: real. Runs anything", False), ("What runs: x", False),
    ("Model and profile: opus", False), ("Brief: docs/x.md", False),  # a "Key: " look at the start
    ("Runs the tests - caf\u00e9 style", False), ("Runs the tests \u2014 fast", False),  # non-ASCII
    ("Costs $5 a run", False), ('Runs "pytest"', False), ("Runs `pytest`", False), ("Runs <b>it</b>", False),
    ("Reads {out_file}", False), ("Sets a=b", False), ("Runs C:\\x", False), ("Runs #1 * 2 [x] & y", False),
    ("(starts nothing)", False),  # it starts with a letter or digit
    ("Runs the tests. ", False), ("Runs  the tests.", False),  # a trailing or doubled space (R-I2-1)
]


@pytest.mark.parametrize("about,ok", CASES)
def test_a_job_s_about_is_one_plain_sentence_or_refused(about, ok):
    doc = with_about(doc_of(JOBS_DIR / "soak.json"), about)
    if ok:
        assert parse_job(doc).about == about
    else:
        with pytest.raises(Refused) as caught:
            parse_job(doc)
        assert str(caught.value) == JOB_REFUSAL


@pytest.mark.parametrize("about,ok", CASES)
def test_the_stage_end_script_s_about_follows_the_same_rule(about, ok):
    doc = with_about(doc_of(CHECKS), about)
    if ok:
        assert parse_script(doc).about == about
    else:
        with pytest.raises(Refused) as caught:
            parse_script(doc)
        assert str(caught.value) == SCRIPT_REFUSAL


@pytest.mark.parametrize("about,ok", CASES)
def test_the_special_restart_job_s_about_follows_the_same_rule(about, ok):
    doc = with_about(doc_of(JOBS_DIR / "restart-collector.json"), about)
    if ok:
        assert parse_job(doc, "restart-collector").about == about
    else:
        with pytest.raises(Refused, match=r"^The job's about is not "):
            parse_job(doc, "restart-collector")


def test_the_rule_is_one_shared_check():
    assert jobs.stage_checks.check_about is stage_checks.check_about
    for about, ok in CASES:
        assert stage_checks.check_about(about) is ok, about


def test_a_template_without_about_still_loads_with_none():
    assert "about" in jobs.JOB_OPTIONAL and "about" not in jobs.JOB_KEYS
    assert "about" in stage_checks.SCRIPT_OPTIONAL and "about" not in stage_checks.SCRIPT_KEYS
    for job_id in BUILTIN_JOBS:
        assert parse_job(with_about(doc_of(JOBS_DIR / f"{job_id}.json"), drop=True), job_id).about is None
    assert parse_script(with_about(doc_of(CHECKS), drop=True)).about is None


def test_an_unknown_key_names_about_in_the_refusal_and_the_required_keys_stay_required():
    with pytest.raises(Refused, match=r"an optional where, special and about\.$"):
        parse_job({**doc_of(JOBS_DIR / "soak.json"), "abuot": "x"})
    with pytest.raises(Refused, match=r"^The script template's keys are not id, kind, title, commands and an optional about\.$"):
        parse_script({**doc_of(CHECKS), "abuot": "x"})
    no_title = {k: v for k, v in doc_of(CHECKS).items() if k != "title"}
    with pytest.raises(Refused, match=r"keys are not"):
        parse_script(no_title)  # (an about never stands in for a required key)


# --- the built-ins ---------------------------------------------------------------------------------------------------------
BUILTIN_ABOUT = {
    "soak": "Watches the running dashboard and collector for the minutes you pick while you use agents, and records only "
            "counts, timings, CPU and RAM; starts no agent.",
    "restart-collector": "Stops the collector and lets its logon task start it again; running agents keep going and are "
                         "picked up again.",
    "full-tests": "Runs every test on a fresh copy of the code at the commit you pick; the copy and its branch stay "
                  "after the run.",  # C9 fix round: plain words (no "pytest suite", no "worktree")
    "stage-end-checks": "Installs the frontend packages offline, then runs pytest, pnpm verify and pnpm e2e in a new "
                        "worktree at the commit the review passed.",
}


def test_every_built_in_template_parses_and_has_its_about():
    found = {p.stem: parse_job(doc_of(p), p.stem) for p in sorted(JOBS_DIR.glob("*.json"))}
    found["stage-end-checks"] = parse_script(doc_of(CHECKS))
    assert set(found) == set(BUILTIN_ABOUT)
    for template_id, template in found.items():
        assert template.about == BUILTIN_ABOUT[template_id], template_id
        assert stage_checks.check_about(template.about)


WRITE_RX = r"\bwrite_text\(|\bwrite_bytes\(|(?<![\w.])open\(|\.write\(|os\.replace\(|shutil\."


def test_the_soak_s_sentence_matches_what_its_script_does():
    """The claim 'starts no agent' and 'records only counts': the soak script only GETs, never starts a process."""
    source = (ROOT / "tools" / "agents_soak.py").read_text(encoding="utf-8")
    assert "starts nothing, stops nothing" in source and "COUNTS AND TIMINGS ONLY" in source
    for word in ("subprocess", "Popen", "os.system", "os.startfile", '"POST"', "TerminateProcess"):
        assert word not in source, word
    assert source.count('conn.request("GET"') == 1 and source.count("conn.request(") == 1
    # review R-4: "records only counts": the one file it writes is its own --out summary
    writes = sorted({m.group(0) for m in re.finditer(WRITE_RX, source)})
    assert writes == ["write_text("] and source.count("write_text(") == 1
    assert "args.out.write_text(json.dumps(summary" in source


# --- the summaries: the line right after the title line, and signed ---------------------------------------------------------
def assert_about_signed(h, prep, about: str, commit, title: str) -> None:
    """The summary's second line is the About line, and only a proof over the summary WITH it commits (a launch is
    single use, so the refused proof spends one prepare and the good proof a second one)."""
    for good in (False, True):
        status, prepared = prep()
        assert status == 200, prepared
        lines = prepared["summary"].split("\n")
        assert lines[0].startswith(title) and lines[1] == f"About: {about}" and len(lines[1]) <= 300
        assert sum(line.startswith("About: ") for line in lines) == 1
        if good:
            status, answer = commit(h, prepared)
            assert status == 200, answer
        else:
            stripped = "\n".join(line for line in lines if not line.startswith("About: "))
            message = launcher.proof_message(prepared["launch_id"], prepared["nonce"], stripped)
            status, answer = h.launcher.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                                                "signature": ALICE.sign_b64(launcher.PURPOSE, message)})
            assert (status, answer["error"]) == (403, "proof refused"), answer


def test_the_soak_summary_has_its_about_line_after_the_title_and_signs_it(tmp_path):
    h = jh(tmp_path)
    assert_about_signed(h, lambda: job_prepare(h, params={"minutes": 5}, privacy="off"), BUILTIN_ABOUT["soak"],
                        job_commit, "Job: Real-agent soak (soak), version ")


def test_the_restart_summary_has_its_about_line_after_the_title_and_signs_it(tmp_path):
    h = rh_harness(tmp_path)
    assert_about_signed(h, lambda: restart_prepare(h, privacy="off"), BUILTIN_ABOUT["restart-collector"],
                        restart_commit, "Job: Restart the collector (restart-collector), version ")


def test_the_stage_end_summary_has_its_about_line_after_the_title_and_signs_it(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    assert_about_signed(h, lambda: h.launcher.prepare(checks_body(h, rev, privacy="off")),
                        BUILTIN_ABOUT["stage-end-checks"], lambda h_, p: h_.commit(p),
                        "Template: Stage-end checks (stage-end-checks), version ")


def test_a_job_without_about_has_no_about_line(tmp_path):
    raw = (JOBS_DIR / "soak.json").read_text(encoding="utf-8")
    doc = json.loads(raw)
    del doc["about"]
    h = jh(tmp_path, extra={"pipeline-templates/jobs/soak.json": json.dumps(doc, indent=2)})
    status, prepared = job_prepare(h, params={"minutes": 5})
    assert status == 200, prepared
    lines = prepared["summary"].split("\n")
    assert not any(line.startswith("About") for line in lines)
    assert lines[1].startswith("Template source: ")  # the title line is followed by what followed it before


def test_an_agent_s_request_for_a_job_keeps_its_warning_first_and_the_about_line_after_the_title(tmp_path):
    """Review R-1: an agent's launch request for the soak: the request lines lead (line 0 is the warning), then the
    job's own summary with its About line right after the Job line, once; the frontend fixture has the same shape."""
    h = jh(tmp_path)
    on(h)
    status, answer = job_ask(h)
    assert status == 200, answer
    status, prepared = h.launcher.prepare({"request_id": answer["request_id"]}, app_port=port_finder())
    assert status == 200, prepared
    lines = prepared["summary"].split("\n")
    assert lines[0].startswith("Requested by an agent: ")
    at = next(i for i, line in enumerate(lines) if line.startswith("Job: Real-agent soak (soak), version "))
    assert at > 0 and lines[at + 1] == f"About: {BUILTIN_ABOUT['soak']}"
    assert sum(line.startswith("About: ") for line in lines) == 1
    fixture = ROOT / "frontend" / "src" / "agents" / "summaryFixtures.ts"
    if fixture.is_file():  # (the mutation tool's copy holds no frontend)
        text = fixture.read_text(encoding="utf-8")
        shape = text[text.index("export const JOB_REQUEST_SUMMARY"):]
        assert '"Requested by an agent: made ' in shape and "  JOB_SUMMARY," in shape.split("].join")[0]
        assert f'"About: {BUILTIN_ABOUT["soak"]}"' in text  # (JOB_SUMMARY's About line, right after its Job line)
