"""tools/agents_dry_run.py: counts only, synthetic by default, --real needed to touch ~/.claude."""

import importlib.util
from pathlib import Path

import agents_fixtures as fx
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("agents_dry_run", ROOT / "tools" / "agents_dry_run.py")
dry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dry)


def test_the_default_run_is_synthetic_prints_counts_only_and_cleans_up(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(AssertionError("must not look at ~"))))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert dry.main([]) == 0
    out = capsys.readouterr().out
    assert "synthetic fixtures" in out and "records by type:" in out and "events by type:" in out
    assert "dedupe_savings=6" in out and "store checks (all must be 0): at_sign=0, path_separator=0, content_fields=0, invalid_events=0" in out
    assert "planted canaries found in the store: 0" in out
    for text in (fx.SYNTH_TEXT, "SYNTHETIC", "CANARY", "canary", "secret-project", "C:\\", "@"):
        assert text not in out
    assert list(tmp_path.glob("agents-dry-run-*")) == []  # the temp tree is deleted


def test_claude_dir_without_real_is_refused_and_touches_nothing(capsys):
    with pytest.raises(SystemExit) as caught:
        dry.main(["--claude-dir", "C:\\somewhere"])
    assert caught.value.code == 2
    assert "--real" in capsys.readouterr().err


def test_real_mode_reads_the_given_folder_read_only_and_prints_counts(capsys, tmp_path):
    root = tmp_path / "claude"
    fx.build_tree(root)
    before = sorted(p.relative_to(root).as_posix() + str(p.stat().st_size) for p in root.rglob("*") if p.is_file())
    assert dry.main(["--real", "--source", "claude", "--claude-dir", str(root)]) == 0  # never the real ~/.gemini (A6)
    out = capsys.readouterr().out
    assert "real ~/.claude" in out and "planted canaries" not in out and fx.SYNTH_TEXT not in out
    after = sorted(p.relative_to(root).as_posix() + str(p.stat().st_size) for p in root.rglob("*") if p.is_file())
    assert before == after  # nothing was written under the folder


def test_a_polluted_ingest_fails_the_run_with_a_count(capsys, monkeypatch, tmp_path):
    original = dry.check_store_clean
    monkeypatch.setattr(dry, "check_store_clean", lambda conn: {**original(conn), "at_sign": 3})
    assert dry.main([]) == 1
    assert "at_sign=3" in capsys.readouterr().out


def test_a_leaked_canary_fails_the_synthetic_run(capsys, monkeypatch):
    real = fx.CANARY_MARKERS
    monkeypatch.setattr(fx, "CANARY_MARKERS", real + ("claude-sonnet-5-5",))  # a marker that IS in every store
    monkeypatch.setattr(dry, "load_fixtures", lambda: fx)
    assert dry.main([]) == 1
    assert "planted canaries found in the store: " in capsys.readouterr().out


def test_dry_run_counts_cover_the_standard_tree(tmp_path):
    root = tmp_path / "claude"
    fx.build_tree(root)
    counts, checks = dry.dry_run(root)
    assert counts["runs"] == 3 and counts["subagent_runs"] == 1 and counts["usage_stored"] == 4
    assert counts["usage_dedupe_savings"] == counts["events.usage"] - 4 == 6
    assert checks == {"at_sign": 0, "path_separator": 0, "content_fields": 0, "invalid_events": 0}
    assert all(type(v) is int for v in counts.values()) and all(type(v) is int for v in checks.values())


# --- A6: the Antigravity part ----------------------------------------------------------------------------------------------
import agents_antigravity_fixtures as ag  # noqa: E402


def test_the_synthetic_run_includes_antigravity_and_prices_by_model(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(AssertionError("must not look at ~"))))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    assert dry.main([]) == 0
    out = capsys.readouterr().out
    assert "antigravity dry run (synthetic fixtures" in out and "antigravity planted canaries found in the store: 0" in out
    assert "steps by type: CHECKPOINT=1, ERROR_MESSAGE=1, GENERIC=2, PLANNER_RESPONSE=6, USER_INPUT=3" in out
    # real, tier-mapped and assumed models are shown apart: CONV1 orchestrates (assumed Pro), CONV5 is solo (assumed Flash),
    # CONV2's call says flash and CONV3's says inherit (from CONV2: flash)
    assert "antigravity:assumed:gemini-3.1-pro-preview requests=4 input=53010 output=3505 cache_read=9000" in out
    assert "antigravity:assumed:gemini-3.8-flash requests=1 input=7 output=1" in out
    assert "antigravity:tier:gemini-3.8-flash requests=2 input=105 output=11" in out and "antigravity:unpriced" not in out
    assert "claude priced: claude-code:claude-sonnet-5-5 requests=" in out
    for text in ag.MARKERS + ("@", "C:\\"):
        assert text not in out, text
    assert list(tmp_path.glob("agents-dry-run-*")) == []


def test_real_antigravity_mode_reads_the_given_folder_read_only(capsys, tmp_path):
    root = ag.build_tree(tmp_path / "antigravity")
    before = sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")
                    if p.is_file())
    assert dry.main(["--real", "--source", "antigravity", "--antigravity-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert "real ~/.gemini/antigravity" in out and "agents dry run (" not in out and "planted canaries" not in out
    after = sorted((p.relative_to(root).as_posix(), p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")
                   if p.is_file())
    assert before == after  # nothing written, not even a -wal or -shm beside the DB
    for text in ag.MARKERS:
        assert text not in out


def test_an_absent_antigravity_folder_is_reported_as_absent(capsys, tmp_path):
    assert dry.main(["--real", "--source", "antigravity", "--antigravity-dir", str(tmp_path / "none")]) == 0
    assert "source_absent=2" in capsys.readouterr().out


def test_antigravity_dir_without_real_is_refused(capsys):
    with pytest.raises(SystemExit) as caught:
        dry.main(["--antigravity-dir", "C:\\somewhere"])
    assert caught.value.code == 2


def test_a_model_outside_the_table_is_never_named(tmp_path):
    events = [{"type": "usage", "ts": "2026-11-16T00:00:00.000Z", "agent": {"kind": "claude-code"},
               "data": {"model": name, "input": 1, "output": 1, "cache_read": 0, "cache_write": 0}}
              for name in ("claude-opus-5-5", "claude-acme-secret-model", "other")]
    totals = dry.priced_totals(events)
    assert set(totals) == {"claude-code:claude-opus-5-5", "claude-code:unpriced"}
    assert totals["claude-code:unpriced"]["requests"] == 2 and totals["claude-code:unpriced"]["unknown"] == 2


def test_model_counts_name_only_model_shaped_ids_and_say_why_a_request_is_unknown():
    def ev(model, **extra):
        return {"type": "usage", "ts": "2026-11-16T00:00:00.000Z", "agent": {"kind": "claude-code"},
                "data": {"model": model, "input": 1, "output": 1, "cache_read": 0, "cache_write": 0, **extra}}
    models = dry.model_counts([ev("claude-opus-5-5"), ev("claude-opus-5-5", speed="other"), ev("claude-zeta-9-1"),
                               ev("other"), ev("claude-Bad Name!")])
    assert models["by_model"]["claude-opus-5-5"] == {"requests": 2, "priced": 1, "unknown": 1}
    assert models["missing"] == {"claude-zeta-9-1": 1, "other": 2}
    assert models["unknown_reasons"] == {"model_not_in_table": 3, "non_standard_request": 1, "other": 0}
    assert "Bad Name" not in dry.format_models(models)
