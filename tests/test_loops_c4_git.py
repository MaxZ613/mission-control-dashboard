"""Stage 5.1 C4: the git-backed parts of a loop with real temp repositories: the grader export and its refusals
(plan §5.1, C0 (c)), the diffs the gates read, the pin summary, tools/new_loop.py, and the template's eval end to end
with the FAKE model (no real model call is ever made: model_call.py honours the fake only under pytest)."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import children
from core.agents import launcher, loops
from core.agents import loop_gates
from core.agents.loops import LoopGitResult as GitResult
from core.agents.loops import ExportError

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "loop-template"
SPEC = (TEMPLATE / "loop.json").read_bytes()


def load(name: str, path: Path):
    """A module by file path under its own name (the template's files are not a package, and nothing on sys.path)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


model_call = load("loop_template_model_call", TEMPLATE / "immutable" / "model_call.py")
task = load("loop_template_task", TEMPLATE / "immutable" / "task.py")
new_loop = load("tools_new_loop", ROOT / "tools" / "new_loop.py")
mc = load("tools_mutation_check_c4", ROOT / "tools" / "mutation_check.py")


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", *args]
    for attempt in range(3):
        try:
            done = children.run(argv, cwd=cwd, capture_output=True, env=env, check=True, timeout=8)
            return done.stdout.decode().strip()
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
            for lock in (Path(cwd) / ".git").glob("*.lock"):
                lock.unlink(missing_ok=True)
    raise AssertionError("unreachable")


def commit_files(repo: Path, files: dict, message: str = "c") -> str:
    for name, data in files.items():
        target = repo / name
        if data is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode())
    git(repo, "add", "-A", "-f")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


BASE_FILES = {"loop.json": SPEC, "immutable/eval.py": b"print('eval')\n", "immutable/model_call.py": b"# calls\n",
              "immutable/holdout/q01.json": b'{"a": 1}\n', "harness/README.md": b"rule: add\n",
              "data/train/q01.json": b"{}\n", "driver.md": b"# d\n"}


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "loop"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit_files(path, BASE_FILES)
    return path


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


GIT = loops.LoopGitRunner()


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def grader_entries(files: dict) -> list:
    return [(p, d if isinstance(d, bytes) else d.encode()) for p, d in files.items()
            if p == "loop.json" or p.startswith("immutable/")]


# --- the export --------------------------------------------------------------------------------------------------------------
def test_export_is_read_only_hashed_and_deleted_after_the_with_block(repo, work):
    commit = head(repo)
    with loops.export_grader(GIT, repo, commit, work) as export:
        assert export.root.parent == export.folder and export.folder.parent == work
        assert sorted(p.relative_to(export.root).as_posix() for p in export.root.rglob("*") if p.is_file()) == [
            "immutable/eval.py", "immutable/holdout/q01.json", "immutable/model_call.py", "loop.json"]
        assert (export.root / "loop.json").read_bytes() == SPEC
        assert not os.access(export.root / "immutable" / "eval.py", os.W_OK)
        assert os.listdir(export.folder) == ["x"]  # SG: the export alone (no tar beside it)
        assert export.tree_hash == loops.tree_hash_entries(grader_entries(BASE_FILES))
        assert {e.path for e in export.files} == {"loop.json", "immutable/eval.py", "immutable/model_call.py",
                                                   "immutable/holdout/q01.json"}
    assert list(work.iterdir()) == []


def test_export_hash_is_stable_and_checked_against_the_stored_hash(repo, work):
    commit = head(repo)
    first = loops.grader_hash_at(GIT, repo, commit, work)
    assert loops.grader_hash_at(GIT, repo, commit, work) == first
    with loops.export_grader(GIT, repo, commit, work, expect_hash=first) as export:
        assert export.tree_hash == first
    with pytest.raises(ExportError, match="Grader files changed"):
        loops.export_grader(GIT, repo, commit, work, expect_hash="0" * 64)
    assert list(work.iterdir()) == []
    with pytest.raises(ExportError, match="sha256"):
        loops.export_grader(GIT, repo, commit, work, expect_hash="xyz")


def test_harness_and_data_changes_leave_the_grader_hash_alone_and_a_grader_change_moves_it(repo, work):
    pin = loops.grader_hash_at(GIT, repo, head(repo), work)
    commit_files(repo, {"harness/README.md": b"rule: add\nrule: mul\n", "data/train/q02.json": b"{}\n"})
    assert loops.grader_hash_at(GIT, repo, head(repo), work) == pin
    commit_files(repo, {"immutable/holdout/q01.json": b'{"a": 2}\n'})
    assert loops.grader_hash_at(GIT, repo, head(repo), work) != pin
    assert not loop_gates.gate_tamper(loops.grader_hash_at(GIT, repo, head(repo), work), pin).passed


def test_export_ignores_the_users_autocrlf(repo, work):
    git(repo, "config", "core.autocrlf", "true")  # (git archive wrote CRLF here without NO_CONVERT; cat-file never converts)
    commit = commit_files(repo, {"immutable/two.py": b"a\nb\n"})
    with loops.export_grader(GIT, repo, commit, work) as export:
        assert (export.root / "immutable" / "two.py").read_bytes() == b"a\nb\n"


def symlink_commit(repo: Path, path: str, target: str) -> str:
    oid = children.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=target.encode(), capture_output=True,
                       check=True, timeout=8).stdout.decode().strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},{path}")
    git(repo, "commit", "-q", "-m", "link")
    return head(repo)


def test_a_committed_symlink_is_refused_before_any_export(repo, work):
    commit = symlink_commit(repo, "immutable/link.ics", "../data/private/calendar.ics")
    planted = PlantedGit()
    with pytest.raises(ExportError, match="not a regular file"):
        loops.export_grader(planted, repo, commit, work)
    assert not any("--batch" in c for c in planted.calls)  # refused from the listing, before any blob is read
    assert list(work.iterdir()) == []


def test_a_symlinked_loop_json_is_refused(repo, work):
    git(repo, "rm", "-q", "--cached", "loop.json")
    commit = symlink_commit(repo, "loop.json", "harness/README.md")
    with pytest.raises(ExportError, match="not a regular file"):
        loops.export_grader(GIT, repo, commit, work)


def test_a_submodule_is_refused(repo, work):
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head(repo)},immutable/sub")
    git(repo, "commit", "-q", "-m", "sub")
    planted = PlantedGit()
    with pytest.raises(ExportError, match="not a regular file"):
        loops.export_grader(planted, repo, head(repo), work)
    assert not any("--batch" in c for c in planted.calls)


@pytest.mark.parametrize("path, text", [
    (".gitattributes", "immutable/model_call.py export-ignore\n"),
    (".gitattributes", "* EXPORT-SUBST\n"),
    ("immutable/.gitattributes", "eval.py export-subst\n"),
    ("immutable/holdout/.gitattributes", "*.json export-ignore\n"),
])
def test_export_attributes_are_refused(repo, work, path, text):
    commit = commit_files(repo, {path: text})
    with pytest.raises(ExportError, match="export- attribute"):
        loops.export_grader(GIT, repo, commit, work)
    assert list(work.iterdir()) == []


def test_an_attribute_that_would_rewrite_content_never_applies(repo, work):
    """SG: `git archive` applied `eol=crlf` (the blob check then refused the export); cat-file --batch writes the
    committed bytes whatever the attributes say, so the export is exactly the commit."""
    commit = commit_files(repo, {"immutable/.gitattributes": "*.py text eol=crlf\n"})
    with loops.export_grader(GIT, repo, commit, work) as export:
        assert (export.root / "immutable" / "eval.py").read_bytes() == b"print('eval')\n"
        assert (export.root / "immutable" / ".gitattributes").read_bytes() == b"*.py text eol=crlf\n"
    assert list(work.iterdir()) == []


def test_a_root_gitattributes_without_export_is_fine_and_not_part_of_the_export(repo, work):
    commit = commit_files(repo, {".gitattributes": "*.md -diff\n"})
    with loops.export_grader(GIT, repo, commit, work) as export:
        assert not (export.root / ".gitattributes").exists()
        assert export.tree_hash == loops.tree_hash_entries(grader_entries(BASE_FILES))


def test_a_committed_data_private_is_refused(repo, work):
    commit = commit_files(repo, {"data/private/calendar.ics": b"BEGIN:VCALENDAR\n"})
    with pytest.raises(ExportError, match="data/private"):
        loops.export_grader(GIT, repo, commit, work)


def test_a_commit_without_eval_or_loop_json_is_refused(repo, work):
    commit = commit_files(repo, {"immutable/eval.py": None})
    with pytest.raises(ExportError, match="no loop.json or no immutable/eval.py"):
        loops.export_grader(GIT, repo, commit, work)


@pytest.mark.parametrize("commit, words", [("HEAD", "not a commit id"), ("A" * 40, "not a commit id"),
                                           ("0" * 40, "could not find"), ("1" * 64, "could not find")])
def test_export_refuses_a_non_commit(repo, work, commit, words):
    with pytest.raises(ExportError, match=words):
        loops.export_grader(GIT, repo, commit, work)


def test_resolve_commit_refuses_a_tree_or_blob_id(repo):
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    with pytest.raises(ExportError):
        loops.resolve_commit(GIT, repo, tree)


# --- the export with a planted git (unsafe listings and tampered batch answers) -----------------------------------------------
class PlantedGit:
    """Real git, except ls-tree output or the `cat-file --batch` answer can be replaced (SG: what a hostile git or
    filter could do; the export used to be a `git archive` tar)."""

    def __init__(self, ls_tree: bytes | None = None, batch=None, fail: str | None = None):
        self.ls_tree, self.batch, self.fail = ls_tree, batch, fail
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []

    def __call__(self, cwd, args, **kw):
        self.calls.append(list(args))
        self.kwargs.append(dict(kw))
        verb = next(a for a in args if not a.startswith("-") and "=" not in a and a != "-c")
        if verb == self.fail:
            return GitResult(1)
        if verb == "ls-tree" and self.ls_tree is not None and "-r" in args:
            return GitResult(0, self.ls_tree)
        done = GIT(cwd, args, **kw)
        if "--batch" in args and self.batch is not None:
            return GitResult(done.code, self.batch(done.out))
        return done


def ls_record(mode: str, oid: str, size: int, path: str) -> bytes:
    return f"{mode} blob {oid} {size:>7}\t{path}".encode() + b"\0"


@pytest.mark.parametrize("path", ["immutable/../loop.json", "../outside", "immutable/a:b", "immutable\\x.py", "/abs",
                                  "immutable/con.py", "immutable/x.", "immutable//y"])
def test_an_unsafe_listed_path_is_refused(repo, work, path):
    planted = PlantedGit(ls_tree=ls_record("100644", "a" * 40, 3, path) + ls_record("100644", "b" * 40, 3, "loop.json"))
    with pytest.raises(ExportError, match="unsafe path"):
        loops.export_grader(planted, repo, head(repo), work)
    assert not any("--batch" in c for c in planted.calls) and list(work.iterdir()) == []


def test_two_paths_differing_only_in_case_are_refused(repo, work):
    listing = b"".join(ls_record("100644", c * 40, 3, p) for c, p in
                       (("a", "loop.json"), ("b", "immutable/eval.py"), ("c", "immutable/Eval.py")))
    with pytest.raises(ExportError, match="upper and lower case"):
        loops.export_grader(PlantedGit(ls_tree=listing), repo, head(repo), work)


def test_a_garbled_listing_is_refused(repo, work):
    with pytest.raises(ExportError, match="unexpected shape"):
        loops.export_grader(PlantedGit(ls_tree=b"100644 blob\0"), repo, head(repo), work)


def flip_first_byte(out: bytes) -> bytes:
    at = out.index(b"\n") + 1
    return out[:at] + bytes([out[at] ^ 1]) + out[at + 1:]


def first_header(out: bytes) -> bytes:
    return out[:out.index(b"\n") + 1]


@pytest.mark.parametrize("tamper, words", [
    (flip_first_byte, "does not match"),  # rewritten bytes (what a filter or export-subst would do)
    (lambda out: out[:-1], "does not match"),  # cut short (the last file's closing newline)
    (lambda out: out[:len(first_header(out))], "does not match"),  # cut inside the first file
    (lambda out: out + b"extra 0 blob\n\n", "more than the committed"),  # one more object
    (lambda out: out.replace(b" blob ", b" tree ", 1), "does not match"),  # another type
    (lambda out: b"x" * 40 + b" missing\n" + out, "does not match"),  # a missing object
    (lambda out: first_header(out).replace(b"blob ", b"blob 1") + out[len(first_header(out)):], "does not match"),
    (lambda out: b"", "does not match"),  # nothing at all
])
def test_a_tampered_batch_answer_is_refused_and_cleaned_up(repo, work, tamper, words):
    """SG: what git hands back for the listed blob ids must be exactly those blobs, in order, nothing more or less (each
    checked against its id and size before it is written); the export folder is deleted on a refusal."""
    for export in (loops.export_grader, loops.export_harness):
        with pytest.raises(ExportError, match=words):
            export(PlantedGit(batch=tamper), repo, head(repo), work)
        assert list(work.iterdir()) == []
    with loops.export_grader(PlantedGit(batch=lambda out: out), repo, head(repo), work) as export:  # the honest answer
        assert export.tree_hash == loops.tree_hash_entries(grader_entries(BASE_FILES))


def test_cleanup_on_every_failure_path(repo, work, monkeypatch):
    commit = head(repo)
    with pytest.raises(ExportError, match="export the grader"):
        loops.export_grader(PlantedGit(fail="cat-file"), repo, commit, work)
    assert list(work.iterdir()) == []
    with pytest.raises(ExportError, match="list the commit"):
        loops.export_grader(PlantedGit(fail="ls-tree"), repo, commit, work)
    with pytest.raises(ExportError, match="find that commit"):
        loops.export_grader(PlantedGit(fail="rev-parse"), repo, commit, work)

    def interrupted(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(loops, "tree_hash_dir", interrupted)  # after the write: read-only files already exist
    for export in (loops.export_grader, loops.export_harness):
        with pytest.raises(KeyboardInterrupt):
            export(GIT, repo, commit, work)
        assert list(work.iterdir()) == []


def test_a_disk_error_while_writing_is_a_refused_export(repo, work, monkeypatch):
    """Review L3: an OSError while writing the export is an ExportError (the runner's reject), not a crash."""
    from core.agents import jobs

    def disk_full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(jobs, "_write_blobs", disk_full)
    for export in (loops.export_grader, loops.export_harness):
        with pytest.raises(ExportError, match="could not be written"):
            export(GIT, repo, head(repo), work)
        assert list(work.iterdir()) == []


def test_remove_tree_deletes_read_only_files(tmp_path):
    (tmp_path / "x" / "a").mkdir(parents=True)
    (tmp_path / "x" / "a" / "f").write_bytes(b"1")
    os.chmod(tmp_path / "x" / "a" / "f", stat.S_IREAD)
    loops.remove_tree(tmp_path / "x")
    assert not (tmp_path / "x").exists()
    loops.remove_tree(tmp_path / "x")  # already gone: no error


def test_the_batch_read_ignores_attribute_files_and_never_converts(repo, work):
    """SG: one cat-file --batch for the listed blob ids, with no attributes file and no line-ending conversion (cat-file
    applies neither without --filters, so these flags are belt and braces), and replace refs ignored."""
    planted = PlantedGit()
    with loops.export_grader(planted, repo, head(repo), work):
        pass
    (index,) = [i for i, c in enumerate(planted.calls) if "--batch" in c]
    batch = planted.calls[index]
    assert batch == [*loops.GIT_GLOBAL, "-c", f"core.attributesFile={os.devnull}", *loops.NO_CONVERT, "cat-file", "--batch"]
    listing = loops.list_grader_tree(GIT, repo, head(repo))
    sent = planted.kwargs[index]
    assert sent["stdin"] == "".join(f"{e.oid}\n" for e in listing).encode()
    assert sent["max_out"] >= sum(e.size for e in listing) + len(listing) * 90  # room for every header (sha256 too)
    assert all(c[:2] == loops.GIT_GLOBAL for c in planted.calls)  # review R6: every call ignores replace refs


def test_a_replaced_object_does_not_change_the_export(repo, work):
    """Review R6: `git replace` of a grader blob (or a whole commit) is ignored: the export is the committed bytes."""
    commit = head(repo)
    pin = loops.grader_hash_at(GIT, repo, commit, work)
    evil = children.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"print('evil')\n",
                        capture_output=True, check=True, timeout=8).stdout.decode().strip()
    git(repo, "replace", git(repo, "rev-parse", f"{commit}:immutable/eval.py"), evil)
    other = commit_files(repo, {"immutable/eval.py": b"print('other')\n"})
    git(repo, "replace", "-f", commit, other)
    with loops.export_grader(GIT, repo, commit, work, expect_hash=pin) as export:
        assert (export.root / "immutable" / "eval.py").read_bytes() == b"print('eval')\n"


# --- the harness export (review R2) -------------------------------------------------------------------------------------------
def test_export_harness_is_exactly_the_committed_harness(repo, work):
    commit_files(repo, {"harness/skills/a.md": b"rule: mul\n", ".gitattributes": b"*.md -diff\n"})
    commit = head(repo)
    (repo / "harness" / ".gitignore").write_text("x.md\n")  # untracked and ignored files in the worktree
    (repo / "harness" / "x.md").write_text("rule: sub\n")
    (repo / "harness" / "untracked.md").write_text("u\n")
    with loops.export_harness(GIT, repo, commit, work) as export:
        files = sorted(p.relative_to(export.harness).as_posix() for p in export.harness.rglob("*") if p.is_file())
        assert files == ["README.md", "skills/a.md"]
        assert export.tree_hash == loops.tree_hash_entries([("README.md", b"rule: add\n"), ("skills/a.md", b"rule: mul\n")])
        assert export.tree_hash != loops.harness_tree_hash(repo / "harness")  # the disk holds more than the commit
        assert not os.access(export.harness / "README.md", os.W_OK)
        assert model_call.build_context(export.harness).count("## file:") == 2
    assert list(work.iterdir()) == []


def test_export_harness_refuses_links_attributes_and_an_empty_harness(repo, work):
    with pytest.raises(ExportError, match="export the harness"):  # a failure after the folder exists: it is deleted
        loops.export_harness(PlantedGit(fail="cat-file"), repo, head(repo), work)
    assert list(work.iterdir()) == []
    planted = PlantedGit()
    link = symlink_commit(repo, "harness/link.md", "../immutable/holdout/q01.json")
    with pytest.raises(ExportError, match="not a regular file"):
        loops.export_harness(planted, repo, link, work)
    git(repo, "rm", "-q", "--cached", "harness/link.md")
    root_attrs = commit_files(repo, {".gitattributes": "harness/README.md export-subst\n"})  # read at the root too
    with pytest.raises(ExportError, match="export- attribute"):
        loops.export_harness(GIT, repo, root_attrs, work)
    attrs = commit_files(repo, {".gitattributes": None, "harness/.gitattributes": "*.md export-ignore\n"})
    with pytest.raises(ExportError, match="export- attribute"):
        loops.export_harness(GIT, repo, attrs, work)
    empty = commit_files(repo, {"harness/.gitattributes": None, "harness/README.md": None})
    with pytest.raises(ExportError, match="no harness"):
        loops.export_harness(GIT, repo, empty, work)
    listing = b"".join(ls_record("100644", c * 40, 3, p) for c, p in (("a", "harness/A.md"), ("b", "harness/a.md")))
    with pytest.raises(ExportError, match="upper and lower case"):
        loops.export_harness(PlantedGit(ls_tree=listing), repo, head(repo), work)
    assert list(work.iterdir()) == []


def test_diff_new_modes_flags_a_committed_link(repo):
    parent = head(repo)
    cand = symlink_commit(repo, "harness/link.md", "../immutable/eval.py")
    modes = loops.diff_new_modes(GIT, repo, parent, cand)
    assert modes == ["120000"]
    paths = [p for _, p in loops.diff_name_status(GIT, repo, parent, cand)]
    assert not loop_gates.gate_scope(paths, new_modes=modes).passed
    later = commit_files(repo, {"harness/b.md": b"b\n", "harness/README.md": None})
    # README.md and the link (only in the index, never on disk, so `add -A` drops it) deleted; b.md added
    assert sorted(loops.diff_new_modes(GIT, repo, cand, later)) == ["000000", "000000", "100644"]
    assert loops.diff_new_modes(GIT, repo, later, later) == []


# --- the pin summary and the diffs ---------------------------------------------------------------------------------------------
def test_pin_summary_lists_files_sizes_date_and_changes(repo, work):
    first = head(repo)
    summary = loops.pin_summary(GIT, repo, first, work)
    assert summary.commit == first and summary.changed_since is None
    assert dict(summary.files)["loop.json"] == len(SPEC) and dict(summary.files)["immutable/eval.py"] == 14
    assert summary.author_date[:4].isdigit() and "T" in summary.author_date
    assert summary.tree_hash == loops.grader_hash_at(GIT, repo, first, work)
    second = commit_files(repo, {"immutable/eval.py": b"print(2)\n", "immutable/new.py": b"x\n",
                                 "harness/README.md": b"changed\n"})
    later = loops.pin_summary(GIT, repo, second, work, previous=first)
    assert later.changed_since == ("immutable/eval.py", "immutable/new.py")
    assert list(work.iterdir()) == []


def test_diffs_name_status_and_numstat(repo):
    parent = head(repo)
    git(repo, "mv", "harness/README.md", "harness/MAIN.md")
    cand = commit_files(repo, {"harness/skills/a.md": b"1\n2\n3\n", "harness/bin.dat": b"\x00\x01\x02",
                               "driver.md": b"# d\nmore\n"})
    status = loops.diff_name_status(GIT, repo, parent, cand)
    assert sorted(status) == [("A", "harness/MAIN.md"), ("A", "harness/bin.dat"), ("A", "harness/skills/a.md"),
                              ("D", "harness/README.md"), ("M", "driver.md")]  # a rename is a delete and an add
    assert not loop_gates.gate_scope((p for _, p in status), new_modes=loops.diff_new_modes(GIT, repo, parent, cand)).passed
    numstat = {path: (a, d) for a, d, path in loops.diff_numstat(GIT, repo, parent, cand)}
    assert numstat["harness/skills/a.md"] == (3, 0) and numstat["harness/bin.dat"] == (None, None)
    assert numstat["driver.md"] == (1, 0) and numstat["harness/README.md"] == (0, 1)
    only = loops.diff_name_status(GIT, repo, parent, cand, ["harness"])
    assert all(p.startswith("harness/") for _, p in only)
    assert loops.diff_name_status(GIT, repo, parent, parent) == []
    with pytest.raises(ExportError):
        loops.diff_numstat(GIT, repo, parent, "HEAD")


# --- review M1: git's whole answer or a refusal, never a cut-off one ----------------------------------------------------------
def test_the_loop_git_runner_marks_an_answer_past_its_limit_incomplete(repo):
    data = bytes(range(256)) * 40  # 10,240 bytes
    commit_files(repo, {"harness/blob.bin": data})
    oid = git(repo, "rev-parse", "HEAD:harness/blob.bin")
    exact = loops.LoopGitRunner(max_out=len(data))(repo, ["cat-file", "blob", oid])
    assert (exact.code, exact.out, exact.complete) == (0, data, True)
    cut = loops.LoopGitRunner(max_out=len(data) - 1)(repo, ["cat-file", "blob", oid])
    assert (cut.code, cut.out, cut.complete) == (0, data[:-1], False)
    assert loops.MAX_GIT_OUT == 16 * 1024 * 1024 and loops.LoopGitRunner().max_out == loops.MAX_GIT_OUT
    assert loops.MAX_GIT_OUT > loops.MAX_EXPORT_FILES * 2 * 1024  # a 5,000-file listing with long paths still fits


def test_a_runner_that_cannot_say_its_answer_is_whole_fails_closed(repo):
    commit = head(repo)
    assert loops.resolve_commit(GIT, repo, commit) == commit
    with pytest.raises(ExportError, match="too long to read in full"):
        loops.resolve_commit(launcher.GitRunner(), repo, commit)  # GitResult has no `complete`: refused
    with pytest.raises(ExportError, match="too long to read in full"):
        loops.resolve_commit(lambda cwd, args, **kw: GitResult(0, commit.encode(), False), repo, commit)


def test_a_diff_longer_than_128_kb_is_read_in_full_or_refused(repo):
    """A 1,401-file candidate: launcher.GitRunner would have cut the name list at 128 KB (the rung gate then saw only
    part of the diff); the loops runner reads all of it, and with a smaller limit refuses instead of cutting."""
    parent = head(repo)
    names = [f"harness/skills/{i:04}-{'x' * 90}.md" for i in range(1401)]
    for name in names:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(b"rule\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "many")
    cand = head(repo)
    raw = loops.LoopGitRunner()(repo, [*loops.GIT_GLOBAL, "diff", "--name-status", "-z", "--no-renames", parent, cand])
    assert raw.complete and len(raw.out) > 128 * 1024
    status = loops.diff_name_status(GIT, repo, parent, cand)
    assert len(status) == 1401 and sorted(p for _, p in status) == names
    assert len(loops.diff_numstat(GIT, repo, parent, cand)) == 1401
    assert len(loops.diff_new_modes(GIT, repo, parent, cand)) == 1401
    small = loops.LoopGitRunner(max_out=64 * 1024)
    for read in (loops.diff_name_status, loops.diff_numstat, loops.diff_new_modes):
        with pytest.raises(ExportError, match="too long to read in full"):
            read(small, repo, parent, cand)
    assert launcher.GitRunner()(repo, ["diff", "--name-status", "-z", parent, cand]).out.count(b"\0") < 2 * 1401
    counts = loops.harness_line_counts(repo / "harness")
    over = loop_gates.gate_budget(counts, 400, 100_000, 200, rung="5B")
    assert (over.passed, over.reason) == (False, f"Too many files: {len(counts):,} of 200")
    assert loop_gates.gate_budget(counts, 400, 100_000, 200, rung="5A").reason == loop_gates.LIBRARY_FULL


def test_the_pre_gates_on_a_real_5a_candidate(repo, work):
    parent = head(repo)
    spec = loops.parse_loop_spec(SPEC)
    pin = loops.grader_hash_at(GIT, repo, parent, work)
    cand = commit_files(repo, {"harness/skills/mul.md": b"rule: mul\n"})
    status = loops.diff_name_status(GIT, repo, parent, cand)
    results = [loop_gates.gate_scope((p for _, p in status), new_modes=loops.diff_new_modes(GIT, repo, parent, cand)),
               loop_gates.gate_tamper(loops.grader_hash_at(GIT, repo, cand, work), pin),
               loop_gates.gate_repeat(loops.harness_tree_hash(repo / "harness"), {}),
               loop_gates.gate_budget(loops.harness_line_counts(repo / "harness"), 400, 1500, 200, rung=spec.rung),
               loop_gates.gate_rung(spec, status, loops.diff_numstat(GIT, repo, parent, cand))]
    assert [r.gate for r in results] == list(loop_gates.PRE_GATES) and all(r.passed for r in results)
    edit = commit_files(repo, {"harness/skills/mul.md": b"rule: mul\nrule: sub\n"})
    assert not loop_gates.gate_rung(spec, loops.diff_name_status(GIT, repo, cand, edit), []).passed


# --- tools/new_loop.py ---------------------------------------------------------------------------------------------------------
def template_files() -> set[str]:
    return {p.relative_to(TEMPLATE).as_posix() for p in TEMPLATE.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts}


def test_new_loop_copies_the_template_and_makes_one_commit(tmp_path):
    target = tmp_path / "mc-loop-x"
    commit = new_loop.new_loop(target)
    assert git(target, "rev-list", "--count", "HEAD") == "1" and head(target) == commit
    assert git(target, "status", "--porcelain") == ""
    committed = set(git(target, "ls-files").splitlines())
    assert committed == template_files()
    assert loops.parse_loop_spec((target / "loop.json").read_bytes()).baseline == "initial"
    with loops.export_grader(GIT, target, commit, tmp_path / "exports") as export:
        assert (export.root / "immutable" / "eval.py").exists()


def test_new_loop_accepts_an_existing_empty_folder_and_refuses_anything_else(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert new_loop.main([str(empty)]) == 0
    assert "first commit" in capsys.readouterr().out
    full = tmp_path / "full"
    full.mkdir()
    (full / "keep.txt").write_text("mine")
    assert new_loop.main([str(full)]) == 2
    assert "not empty" in capsys.readouterr().err and os.listdir(full) == ["keep.txt"]
    afile = tmp_path / "file.txt"
    afile.write_text("x")
    with pytest.raises(new_loop.Refused, match="not a folder"):
        new_loop.new_loop(afile)
    with pytest.raises(new_loop.Refused, match="parent does not exist"):
        new_loop.new_loop(tmp_path / "no" / "such")
    inside = ROOT / "loop-template-copy"
    try:
        with pytest.raises(new_loop.Refused, match="inside the dashboard repo"):
            new_loop.new_loop(inside)
        assert not inside.exists()
    finally:
        loops.remove_tree(inside)  # (only if the refusal broke and made one)


def test_new_loop_empties_the_folder_when_git_fails(tmp_path):
    def failing(cwd, args, **kw):
        return GitResult(1) if "commit" in args else GIT(cwd, args)
    target = tmp_path / "fresh"
    with pytest.raises(new_loop.Refused, match="commit failed"):
        new_loop.new_loop(target, git=failing)
    assert not target.exists()
    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(new_loop.Refused, match="init failed"):
        new_loop.new_loop(existing, git=lambda cwd, args, **kw: GitResult(1))
    assert existing.is_dir() and list(existing.iterdir()) == []


def test_new_loop_uses_a_fallback_identity_only_when_none_is_set(tmp_path):
    seen = []

    def no_identity(cwd, args, **kw):
        seen.append(list(args))
        return GitResult(1) if args[:2] == ["config", "--get"] else GIT(cwd, args)
    target = tmp_path / "anon"
    new_loop.new_loop(target, git=no_identity)
    commit_call = next(a for a in seen if "commit" in a)
    assert commit_call[:4] == ["-c", "user.name=Mission Control", "-c", "user.email=mission-control@localhost"]
    assert git(target, "log", "-1", "--format=%an") == "Mission Control"


def test_new_loop_refuses_a_broken_template(tmp_path):
    broken = tmp_path / "tpl"
    broken.mkdir()
    (broken / "loop.json").write_text("{}")
    with pytest.raises(loops.LoopError):
        new_loop.new_loop(tmp_path / "x", template=broken)
    assert not (tmp_path / "x").exists()


# --- the template's files ------------------------------------------------------------------------------------------------------
def test_the_template_has_the_planned_files():
    files = template_files()
    for name in ("loop.json", "immutable/eval.py", "immutable/model_call.py", "immutable/holdout/README",
                 "harness/README.md", "data/README", ".gitignore", "driver.md"):
        assert name in files, name
    assert "data/private/" in (TEMPLATE / ".gitignore").read_text().splitlines()
    spec = loops.parse_loop_spec(SPEC)
    for split, folder in (("train", "data/train"), ("dev", "data/dev"), ("holdout", "immutable/holdout")):
        assert len(task.load_items(TEMPLATE / folder)) == spec.splits[split]


def test_driver_md_speaks_plain_words():
    text = (TEMPLATE / "driver.md").read_text(encoding="utf-8")
    assert not __import__("re").search(r"\b(train|dev|holdout)\b", text, flags=2)
    for words in ("harness/", "practice", "check", "unseen", "Skill library is add-only", "approval"):
        assert words in text


# --- model_call.py ---------------------------------------------------------------------------------------------------------------
def test_build_argv_uses_exactly_the_c0_flags():
    assert model_call.build_argv("claude", "haiku") == [
        "claude", "-p", "--model", "haiku", "--output-format", "json", "--setting-sources", "project",
        "--no-session-persistence", "--strict-mcp-config", "--permission-mode", "dontAsk", "--max-turns", "1",
        "--tools", ""]
    with_tools = model_call.build_argv("claude", "sonnet", tools=("Read", "Write"), allowed_tools=("Write(./**)",),
                                       max_turns=10)
    assert with_tools[-6:] == ["--max-turns", "10", "--tools", "Read,Write", "--allowed-tools", "Write(./**)"]
    assert "bypassPermissions" not in with_tools


@pytest.mark.parametrize("kw", [{"model": "gpt"}, {"model": "haiku", "max_turns": 0}, {"model": "haiku", "max_turns": True},
                                {"model": "haiku", "allowed_tools": ("Write(./**)",)},
                                {"model": "haiku", "tools": ()}, {"model": "haiku", "tools": ("Bash(x)",)},
                                {"model": "haiku", "tools": ("Write",), "allowed_tools": ("Write",)}])
def test_build_argv_refusals(kw):
    with pytest.raises(model_call.ModelCallError):
        model_call.build_argv("claude", **kw)


def cli_json(**over) -> bytes:
    doc = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 20, "num_turns": 1,
           "total_cost_usd": 0.004, "permission_denials": [{"tool_name": "Write"}], "result": "42",
           "usage": {"input_tokens": 9}, "session_id": "s"}
    doc.update(over)
    return json.dumps(doc).encode()


def test_parse_cli_json_reads_only_the_allowlist():
    result = model_call.parse_cli_json(cli_json())
    assert result == model_call.CallResult("42", 0.004, 20, 1, 1)


@pytest.mark.parametrize("raw", [cli_json(is_error=True), cli_json(is_error=None), cli_json(subtype="error_max_turns"),
                                 cli_json(total_cost_usd=None), cli_json(total_cost_usd=-1), cli_json(total_cost_usd=51),
                                 cli_json(total_cost_usd=True), b'{"subtype": "success", "is_error": false, "total_cost_usd": NaN, "result": "x"}',
                                 cli_json(result=None), cli_json(result=42), cli_json(permission_denials="x"),
                                 cli_json(num_turns=-1), b"[]", b"not json", b"\xff", b" " * (model_call.MAX_OUTPUT_BYTES + 1)])
def test_parse_cli_json_refusals(raw):
    with pytest.raises(model_call.ModelCallError):
        model_call.parse_cli_json(raw)


def test_the_fake_model_needs_both_switches(monkeypatch):
    assert not model_call.fake_enabled({"MC_LOOP_FAKE_MODEL": "1"})
    assert not model_call.fake_enabled({"PYTEST_CURRENT_TEST": "x"})
    assert not model_call.fake_enabled({"MC_LOOP_FAKE_MODEL": "true", "PYTEST_CURRENT_TEST": "x"})
    assert model_call.fake_enabled({"MC_LOOP_FAKE_MODEL": "1", "PYTEST_CURRENT_TEST": "x"})
    monkeypatch.setenv("MC_LOOP_FAKE_MODEL", "1")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(model_call.ModelCallError, match="tests only"):
        model_call.fake_cli(["x"], "QUESTION: 1 add 2", cwd=".", timeout=1)


def test_call_adds_up_cost_and_never_prints(monkeypatch, capsys):
    monkeypatch.delenv("MC_LOOP_FAKE_MODEL", raising=False)
    monkeypatch.setattr(model_call.shutil, "which", lambda name: "C:/bin/claude.exe")
    sent = []

    def runner(argv, prompt, *, cwd, timeout):
        sent.append((argv, prompt, timeout))
        return 0, cli_json(result="secret answer 7", total_cost_usd=0.25)
    ledger = model_call.Ledger()
    for _ in range(3):
        assert model_call.call("p", model="haiku", ledger=ledger, runner=runner, timeout=9) == "secret answer 7"
    assert ledger.total_cost_usd == pytest.approx(0.75) and ledger.calls == 3 and ledger.denials == 3
    assert sent[0][0][0] == "C:/bin/claude.exe" and sent[0][1] == "p" and sent[0][2] == 9
    out = capsys.readouterr()
    assert "secret" not in out.out + out.err


def test_call_failures(monkeypatch):
    monkeypatch.delenv("MC_LOOP_FAKE_MODEL", raising=False)
    ledger = model_call.Ledger()
    monkeypatch.setattr(model_call.shutil, "which", lambda name: None)
    with pytest.raises(model_call.ModelCallError, match="not found"):
        model_call.call("p", model="haiku", ledger=ledger)
    monkeypatch.setattr(model_call.shutil, "which", lambda name: "C:/bin/claude.exe")
    with pytest.raises(model_call.ModelCallError, match="exited"):
        model_call.call("p", model="haiku", ledger=ledger, runner=lambda *a, **k: (1, cli_json()))
    with pytest.raises(model_call.ModelCallError, match="empty or too long"):
        model_call.call("", model="haiku", ledger=ledger)
    with pytest.raises(model_call.ModelCallError, match="reported an error"):
        model_call.call("p", model="haiku", ledger=ledger, runner=lambda *a, **k: (0, cli_json(is_error=True)))
    assert ledger.calls == 0 and ledger.total_cost_usd == 0


def test_find_cli_refuses_a_cli_in_the_working_folder_and_takes_an_absolute_path(tmp_path, monkeypatch):
    planted = tmp_path / "claude.bat"
    planted.write_text("@echo off\n")
    monkeypatch.setattr(model_call.shutil, "which", lambda name: str(planted))
    with pytest.raises(model_call.ModelCallError, match="working folder"):
        model_call.find_cli(None, str(tmp_path))
    elsewhere = tmp_path / "bin"
    elsewhere.mkdir()
    (elsewhere / "claude.exe").write_bytes(b"")
    monkeypatch.setattr(model_call.shutil, "which", lambda name: str(elsewhere / "claude.exe"))
    assert model_call.find_cli(None, str(tmp_path)) == str(elsewhere / "claude.exe")
    assert model_call.find_cli(str(elsewhere / "claude.exe"), str(tmp_path)) == str(elsewhere / "claude.exe")
    monkeypatch.chdir(elsewhere)  # "claude.exe" now exists relative to the current folder: still refused
    for bad in ("claude.exe", str(elsewhere / "missing.exe"), str(elsewhere)):
        with pytest.raises(model_call.ModelCallError, match="absolute path"):
            model_call.find_cli(bad, str(tmp_path))


def test_call_passes_the_given_cli_and_working_folder(monkeypatch, tmp_path):
    monkeypatch.delenv("MC_LOOP_FAKE_MODEL", raising=False)
    cli = tmp_path / "claude.exe"
    cli.write_bytes(b"")
    seen = []

    def runner(argv, prompt, *, cwd, timeout):
        seen.append((argv[0], cwd))
        return 0, cli_json()
    model_call.call("p", model="haiku", ledger=model_call.Ledger(), runner=runner, cli=str(cli), cwd=str(tmp_path))
    assert seen == [(str(cli), str(tmp_path))]


def test_a_malformed_loop_json_fails_without_a_traceback(tmp_path):
    root = tmp_path / "export"
    shutil.copytree(TEMPLATE / "immutable", root / "immutable", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "loop.json").write_text('{"primary": "accuracy", "models": []}')
    outdir = tmp_path / "out"
    outdir.mkdir()
    done = run_eval(root, TEMPLATE / "harness", "holdout", outdir / "h.json")
    assert done.returncode == 2 and b"Traceback" not in done.stderr and b"eval failed: TypeError" in done.stderr


def _alive(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


@pytest.mark.skipif(sys.platform != "win32", reason="the pid-tree kill is the Windows path")
@pytest.mark.machine_dependent("the spare PC's run is outside the ssh job, so a process-tree kill does not end the tree the way it does here (a worker can crash)")
def test_a_timeout_ends_the_whole_process_tree(tmp_path):
    pids = tmp_path / "pids.txt"
    script = ("import os, subprocess, sys, time\n"
              f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
              "time.sleep(60)\n")
    started = time.monotonic()
    with pytest.raises(model_call.ModelCallError, match="too long"):
        model_call.run_cli([sys.executable, "-c", script], "prompt", cwd=str(tmp_path), timeout=3)
    assert time.monotonic() - started < 20
    assert pids.exists()
    for pid in map(int, pids.read_text().split()):
        deadline = time.monotonic() + 5
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(pid), pid


def test_run_cli_passes_the_prompt_on_stdin(tmp_path):
    code, out = model_call.run_cli([sys.executable, "-c", "import sys; print(sys.stdin.read()[::-1])"], "abc",
                                   cwd=str(tmp_path), timeout=20)
    assert code == 0 and out.strip() == b"cba"


def test_build_context_sends_harness_markdown_sorted_and_skips_the_rest(tmp_path):
    h = tmp_path / "harness"
    (h / "skills" / "b").mkdir(parents=True)
    (h / ".claude" / "skills").mkdir(parents=True)
    (h / "README.md").write_text("main\n")
    (h / "skills" / "a.md").write_text("A")
    (h / "skills" / "b" / "c.MD").write_text("C")
    (h / "notes.txt").write_text("not sent")
    (h / ".claude" / "skills" / "x.md").write_text("never")
    context = model_call.build_context(h)
    assert context == "## file: README.md\nmain\n\n## file: skills/a.md\nA\n\n## file: skills/b/c.MD\nC\n"
    (h / "big.md").write_bytes(b"x" * (model_call.MAX_CONTEXT_BYTES + 1))
    with pytest.raises(model_call.ModelCallError, match="too large"):
        model_call.build_context(h)
    with pytest.raises(model_call.ModelCallError, match="missing"):
        model_call.build_context(tmp_path / "nope")


def test_build_context_refuses_a_junction(tmp_path):
    _winapi = pytest.importorskip("_winapi")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "holdout.md").write_text("secret")
    (tmp_path / "harness").mkdir()
    _winapi.CreateJunction(str(tmp_path / "outside"), str(tmp_path / "harness" / "skills"))
    with pytest.raises(model_call.ModelCallError, match="link"):
        model_call.build_context(tmp_path / "harness")


@pytest.mark.parametrize("prompt, answer", [
    ("rule: add\nQUESTION: 3 add 4\n", "7"), ("rule: add\nQUESTION: 3 mul 4\n", "7"),
    ("rule: add\nrule: mul\nQUESTION: 3 mul 4\n", "12"), ("RULE: SUB\nQUESTION: 3 sub 4\n", "-1"),
    ("rule: words\nrule: add\nQUESTION: 3 add 4\n", "a number"), ("nothing", "I do not know."),
    ("QUESTION: 9 mul 9\nrule: mul\nQUESTION: 2 mul 3\n", "6"),  # the last question counts
    ("rule: mul now\nQUESTION: 2 mul 3\n", "5"),  # a rule line is exactly `rule: <op>`
])
def test_fake_answer(prompt, answer):
    assert model_call.fake_answer(prompt) == answer


# --- task.py ------------------------------------------------------------------------------------------------------------------
def test_task_item_ids_ignore_spacing_and_line_endings(tmp_path):
    (tmp_path / "a.json").write_bytes(b'{"a": 1, "op": "add", "b": 2}\r\n')
    (tmp_path / "b.json").write_bytes(b'{"op":"mul","b":3,"a":1}')
    (key_a, _), (key_b, _) = task.load_items(tmp_path)
    assert key_a == task.item_id({"b": 2, "a": 1, "op": "add"}) and len(key_b) == 64


@pytest.mark.parametrize("files", [{}, {"a.json": b'{"a": 1, "op": "div", "b": 2}'}, {"a.json": b'{"a": 1, "op": "add"}'},
                                   {"a.json": b'{"a": 1.5, "op": "add", "b": 2}'}, {"a.json": b"[1]"},
                                   {"a.json": b'{"a": 1, "op": "add", "b": 2}', "b.json": b'{"b": 2, "op": "add", "a": 1}'},
                                   {"a.json": b" " * 5000}])
def test_task_load_refusals(tmp_path, files):
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    with pytest.raises(task.TaskError):
        task.load_items(tmp_path)


@pytest.mark.parametrize("answer, want", [("7", (1.0, True, 7)), (" 7\n", (1.0, True, 7)), ("8", (0.0, False, 8)),
                                          ("seven", (0.0, False, None)), ("7.0", (0.0, False, None)), ("", (0.0, False, None))])
def test_task_score(answer, want):
    assert task.score({"a": 3, "op": "add", "b": 4}, answer) == want


# --- the template end to end with the fake model ----------------------------------------------------------------------------
@pytest.fixture
def loop_repo(tmp_path) -> tuple[Path, str]:
    target = tmp_path / "loop"
    return target, new_loop.new_loop(target)


def run_eval(export_root: Path, harness: Path, split: str, out: Path, *extra: str, fake: bool = True):
    env = {k: v for k, v in os.environ.items() if k != model_call.FAKE_ENV}
    if fake:
        env[model_call.FAKE_ENV] = "1"
    return children.run([sys.executable, "-I", str(export_root / "immutable" / "eval.py"), "--harness", str(harness),
                         "--split", split, "--out", str(out), *extra], cwd=out.parent, env=env, capture_output=True,
                        timeout=25)


def test_the_template_eval_runs_end_to_end_from_the_export(loop_repo, tmp_path):
    repo, first = loop_repo
    spec = loops.parse_loop_spec((repo / "loop.json").read_bytes())
    outdir = tmp_path / "out"
    outdir.mkdir()
    with loops.export_grader(GIT, repo, first, tmp_path / "exports") as export:
        done = run_eval(export.root, repo / "harness", "dev", outdir / "dev.json", "--repeat", "3")
        assert done.returncode == 0, done.stderr
        ev = loops.read_eval_file((outdir / "dev.json").read_bytes(), split="dev", primary=spec.primary, runs=3,
                                  items=spec.splits["dev"])
        assert ev.values("accuracy") == [0.5, 0.5, 0.5] and ev.model_calls == 12
        assert ev.cost_usd == pytest.approx(12 * 0.0001) and ev.artifact is None
        assert ev.runs[0].checks == {"answers_are_numbers": True}
        assert ev.runs[0].slices == {"add": 1.0, "sub": 0.0, "mul": 0.0}
        assert b"12 model calls" in done.stdout

        train = run_eval(export.root, repo / "harness", "train", outdir / "train.json")
        assert train.returncode == 0, train.stderr
        tr = loops.read_eval_file((outdir / "train.json").read_bytes(), split="train", primary="accuracy")
        failures = json.loads((outdir / tr.artifact).read_text())["failures"]
        assert tr.artifact == "train.failures.json" and len(failures) == 4
        assert {f["question"].split()[1] for f in failures} == {"sub", "mul"}

        hold = run_eval(export.root, repo / "harness", "holdout", outdir / "hold.json")
        assert hold.returncode == 0, hold.stderr
        ho = loops.read_eval_file((outdir / "hold.json").read_bytes(), split="holdout", primary="accuracy", items=12)  # 5.2 SX: 12 unseen questions
        assert ho.artifact is None and ho.values("accuracy") == [0.0]
        assert not (outdir / "hold.failures.json").exists()


@pytest.mark.machine_dependent("needs more than the 30 s per-test limit on a slower or busier machine (the timeout then ends the whole worker)")
def test_a_skill_that_helps_passes_every_gate_and_one_that_breaks_a_check_fails(loop_repo, tmp_path):
    repo, first = loop_repo
    spec = loops.parse_loop_spec((repo / "loop.json").read_bytes())
    work, outdir = tmp_path / "exports", tmp_path / "out"
    outdir.mkdir()
    pin = loops.grader_hash_at(GIT, repo, first, work)
    seen = {loops.harness_tree_hash(repo / "harness"): 0}

    def score(_disk: Path, split: str, name: str, repeat: int = 1) -> loops.EvalFile:
        """The grader at the pin, the harness exactly as committed at HEAD (review R2), data/ from the checkout."""
        with loops.export_grader(GIT, repo, first, work, expect_hash=pin) as export, \
                loops.export_harness(GIT, repo, head(repo), work) as harness:
            done = run_eval(export.root, harness.harness, split, outdir / f"{name}.json", "--repeat", str(repeat),
                            "--data", str(repo / "data"))
        assert done.returncode == 0, done.stderr
        return loops.read_eval_file((outdir / f"{name}.json").read_bytes(), split=split, primary=spec.primary,
                                    runs=repeat)

    parent_dev = score(repo / "harness", "dev", "parent-dev", 3)
    parent_hold = score(repo / "harness", "holdout", "parent-hold")
    cand = commit_files(repo, {"harness/skills/sub-and-mul.md": b"rule: sub\nrule: mul\n"})
    status = loops.diff_name_status(GIT, repo, first, cand)
    budgets = spec.budgets
    pre = [loop_gates.gate_scope((p for _, p in status), new_modes=loops.diff_new_modes(GIT, repo, first, cand)),
           loop_gates.gate_tamper(loops.grader_hash_at(GIT, repo, cand, work), pin),
           loop_gates.gate_repeat(loops.harness_tree_hash(repo / "harness"), seen),
           loop_gates.gate_budget(loops.harness_line_counts(repo / "harness"), budgets["max_file_lines"],
                             budgets["max_total_lines"], budgets["max_files"], rung=spec.rung),
           loop_gates.gate_rung(spec, status, loops.diff_numstat(GIT, repo, first, cand))]
    assert all(r.passed for r in pre), [r.reason for r in pre]
    cand_dev = score(repo / "harness", "dev", "cand-dev")
    cand_hold = score(repo / "harness", "holdout", "cand-hold")
    assert cand_dev.values("accuracy")[0] > parent_dev.values("accuracy")[0]
    assert loop_gates.gate_hard_checks([r.checks for r in cand_dev.runs + cand_hold.runs]).passed
    nf = loop_gates.gate_noise_floor(parent_hold.item_scores(), cand_hold.item_scores(), parent_dev.item_means(),
                                dev_items=len(parent_dev.item_passes()), margin=spec.budgets["fixed_margin"],
                                direction=spec.direction)
    assert nf.passed and nf.reason == "Better by 1.000, more than the noise (0.020)"  # the fake never varies: the margin
    item = loop_gates.gate_item_check(parent_hold.item_passes(), cand_hold.item_passes(),
                                 [parent_dev.item_passes(i) for i in range(len(parent_dev.runs))],
                                 noun=spec.item_noun, noun_plural=spec.item_noun_plural)
    assert item.passed and item.reason == "Broke 0 questions that used to pass (allowed 1)"

    commit_files(repo, {"harness/skills/words.md": b"rule: words\n"})
    words = score(repo / "harness", "dev", "words-dev")
    failed = loop_gates.gate_hard_checks([r.checks for r in words.runs])
    assert not failed.passed and failed.reason == "It broke the rule 'answers are numbers'"
    assert b"a number" not in (outdir / "words-dev.json").read_bytes()  # the model's text never reaches the eval file


def test_the_eval_fails_closed_without_the_fake_or_with_bad_arguments(loop_repo, tmp_path, monkeypatch):
    repo, first = loop_repo
    outdir = tmp_path / "out"
    outdir.mkdir()
    with loops.export_grader(GIT, repo, first, tmp_path / "exports") as export:
        for extra, harness in ((("--repeat", "6"), repo / "harness"), ((), repo / "nope"),
                               (("--data", str(tmp_path / "empty")), repo / "harness")):
            (outdir / "dev.json").write_text("{}")  # a stale file from an earlier run never passes for this one
            done = run_eval(export.root, harness, "dev", outdir / "dev.json", *extra)
            assert done.returncode == 2 and not (outdir / "dev.json").exists()
            assert b"eval failed" in done.stderr
        # no fake switch and an empty PATH: the real CLI is never found, so nothing is called and nothing is written
        monkeypatch.setenv("PATH", str(tmp_path))
        done = run_eval(export.root, repo / "harness", "dev", outdir / "dev.json", fake=False)
        assert done.returncode == 2 and b"Claude CLI was not found" in done.stderr
        assert not (outdir / "dev.json").exists()


def test_the_candidates_own_files_never_load_into_the_eval(loop_repo, tmp_path):
    """python -I and the export's own folder first on sys.path: a task.py planted in the harness or the cwd is ignored."""
    repo, first = loop_repo
    outdir = tmp_path / "out"
    outdir.mkdir()
    planted = "raise SystemExit('planted module ran')\n"
    (repo / "harness" / "task.py").write_text(planted)
    (outdir / "task.py").write_text(planted)
    (outdir / "model_call.py").write_text(planted)
    with loops.export_grader(GIT, repo, first, tmp_path / "exports") as export:
        done = run_eval(export.root, repo / "harness", "dev", outdir / "dev.json")
    assert done.returncode == 0 and b"planted" not in done.stderr + done.stdout


def test_the_eval_refuses_a_working_folder_inside_the_harness_or_the_export(loop_repo, tmp_path):
    """Review L1: the CLI reads project settings from its working folder up, so the eval runs only from a separate
    folder (C5b passes a fixed one); inside the harness or the export it exits 2 before any model call."""
    repo, first = loop_repo
    outdir = tmp_path / "out"
    outdir.mkdir()
    (repo / "harness" / "skills").mkdir(exist_ok=True)
    env = {**{k: v for k, v in os.environ.items() if k != model_call.FAKE_ENV}, model_call.FAKE_ENV: "1"}
    with loops.export_grader(GIT, repo, first, tmp_path / "exports") as export:
        for cwd in (repo / "harness", repo / "harness" / "skills", export.root, export.root / "immutable"):
            done = children.run([sys.executable, "-I", str(export.root / "immutable" / "eval.py"), "--harness",
                                 str(repo / "harness"), "--split", "dev", "--out", str(outdir / "dev.json")],
                                cwd=cwd, env=env, capture_output=True, timeout=25)
            assert done.returncode == 2 and b"working folder is inside" in done.stderr, cwd
            assert not (outdir / "dev.json").exists() and b"model calls" not in done.stdout
        ok = run_eval(export.root, repo / "harness", "dev", outdir / "dev.json")  # beside them, not inside: fine
        assert ok.returncode == 0, ok.stderr


def test_model_call_refuses_a_working_folder_inside_the_export_or_the_harness(tmp_path, monkeypatch):
    monkeypatch.delenv("MC_LOOP_FAKE_MODEL", raising=False)
    monkeypatch.setattr(model_call.shutil, "which", lambda name: "C:/bin/claude.exe")
    harness = tmp_path / "harness"
    (harness / "deep").mkdir(parents=True)
    ledger = model_call.Ledger()
    runner = lambda *a, **k: (0, cli_json())  # noqa: E731
    for cwd, words in ((model_call.EXPORT_ROOT, "the grader's export"),
                       (model_call.EXPORT_ROOT / "immutable", "the grader's export"),
                       (harness, "the harness"), (harness / "deep", "the harness")):
        with pytest.raises(model_call.ModelCallError, match=f"inside {words}"):
            model_call.call("p", model="haiku", ledger=ledger, runner=runner, cwd=str(cwd), harness=harness)
    assert ledger.calls == 0
    beside = tmp_path / "harness-other"  # a name that starts the same is not inside
    beside.mkdir()
    for cwd in (tmp_path, beside):
        model_call.call("p", model="haiku", ledger=ledger, runner=runner, cwd=str(cwd), harness=harness)
    model_call.call("p", model="haiku", ledger=ledger, runner=runner, cwd=str(harness))  # no harness given: only export
    assert ledger.calls == 3


# --- mutants of this step ------------------------------------------------------------------------------------------------------
def test_every_c4_mutant_applies_exactly_once():
    mine = mc.select_mutants(mc.MUTANTS, prefix="c4:")
    assert len(mine) >= 40
    if not (ROOT.parent / mc.MARKER).exists():  # in a mutation copy the planted bug changes the counted text
        assert mc.check_mutants(mine, ROOT) == ([], [])
