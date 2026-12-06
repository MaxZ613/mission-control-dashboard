"""Public copy export (docs/briefs/public-export.md): tools/public_export.py copies an allow list from a commit, rewrites
the spare PC's names, and scans the result. Every case runs on a temp git repository with made-up private words; the
real ones are never written here. Strings the scan would block on (home paths, key shapes, key headers) are put
together at run time, so this file itself passes the scan when it is exported.
"""

import base64
import datetime
import hashlib
import importlib.util
import io
import sys
import zlib
import os
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("public_export", ROOT / "tools" / "public_export.py")
pex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pex)

# Made-up private words (none of them is anyone's real name, address or machine).
NAME, EMAIL, USER, COMPUTER = "Quill Marrowby", "qmarrowby@example.net", "kestrel9", "QM-DESK7"
HOST, ACCOUNT, PROJECT, PARENT, EXTRA = "zebra-runner", "zrunacct", "sibling-proj", "Parent Folder X", "hushword"
HOMEDIR = "plover-home"
PUB_NOREPLY = "4242+plumpub@users." + "noreply.github.com"  # the made-up noreply address the public repo commits with
SEP = "\\"
HOME_WIN = "C:" + SEP + "Users" + SEP + "otherperson" + SEP + "notes.txt"
HOME_ESCAPED = "C:" + SEP * 2 + "Users" + SEP * 2 + "otherperson"
HOME_GITBASH = "/c/Us" + "ers/otherperson"
HOME_LINUX = "/ho" + "me/otherperson"
FAKE_KEY = "sk-" + "ant-" + "Q" * 32
FAKE_GH = "gh" + "p_" + "Z" * 36
KEY_HEADER = "-----BEGIN " + "RSA PRIVATE KEY-----"
RANDOM_HEX = hashlib.sha1(b"made-up").hexdigest()  # 40 random-looking hex characters, made at run time
RANDOM_B64 = base64.b64encode(hashlib.sha256(b"made-up").digest()).decode()  # a random-looking base64 token
PLANTED = [NAME, EMAIL, USER, COMPUTER, HOST, ACCOUNT, PROJECT, PARENT, EXTRA, "otherperson", FAKE_KEY, FAKE_GH,
           "PRIVATE KEY"]


@pytest.fixture(autouse=True)
def children_run(monkeypatch):
    monkeypatch.setattr(pex, "RUN", children.run)


def markers(**over):
    base = dict(name=NAME, email=EMAIL, user=USER, computer=COMPUTER, spare_host=HOST, spare_account=ACCOUNT,
                projects=[PROJECT], parent=PARENT, extra=[EXTRA], home=HOMEDIR, noreply=PUB_NOREPLY)
    base.update(over)
    return pex.Markers(**base)


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", "-c", "core.hooksPath=NUL", *args]
    done = children.run(argv, cwd=cwd, capture_output=True, env=env, check=True, timeout=20)
    return done.stdout.decode().strip()


def write(repo: Path, files: dict[str, str | bytes]) -> None:
    for name, body in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            target.write_bytes(body)
        else:
            target.write_text(body, encoding="utf-8", newline="")


def commit(repo: Path, files: dict[str, str | bytes], email: str = "") -> str:
    """With `email`, the commit's author and committer address (a later -c wins over the helper's own)."""
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, *(("-c", f"user.email={email}") if email else ()), "commit", "-q", "-m", "c")
    return git(repo, "rev-parse", "HEAD")


CLEAN = {
    "server.py": "print('hello')\n",
    "core/store.py": "VALUE = 1  # see https://api.example.com/users/42\n",
    "tests/test_x.py": "def test_x():\n    assert True\n",
    "tests/fixtures/sample.json": '{"a": 1}\n',
    "frontend/package.json": '{"name": "app"}\n',
    "frontend/src/demo/__fixtures__/ok.json": '{"ok": true}\n',
    "loop-template/data/dev/q01.json": '{"q": 1}\n',
    "requirements.txt": "fastapi\n",
    "pytest.ini": "[pytest]\n",
    "main.py": "print('v1')\n",
    "modules/clock.py": "X = 1\n",
    "theme.py": "DARK = 1\n",
    "docs/public/README.md": "# Read me\n",
    "docs/briefs/step.md": "a brief\n",
    "docs/v2-plan.md": "a plan\n",
    "docs/process-journal.md": "journal\n",
    ".claude/settings.json": "{}\n",
    ".mc/test-runs.jsonl": "{}\n",
    "data/private/x.txt": "x\n",
    "tools/spikes/probe.py": "X = 1\n",
    "tools/demo.py": "X = 2\n",
    "AGENTS.md": "agents\n",
}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "parent" / "the repo"  # a space in the path, as in the real one
    root.mkdir(parents=True)
    git(root, "init", "-q")
    commit(root, CLEAN)
    return root


@pytest.fixture
def out(tmp_path):
    return tmp_path / "export"


def files_in(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


# --- what goes out -----------------------------------------------------------------------------------------------------
def test_a_clean_commit_exports_the_allow_list_and_passes(repo, out):
    result = pex.export(repo, "HEAD", out, markers())
    assert result.code == pex.EXIT_OK and result.scan.clean
    got = files_in(out)
    assert got == {"server.py", "core/store.py", "tests/test_x.py", "tests/fixtures/sample.json",
                   "frontend/package.json", "frontend/src/demo/__fixtures__/ok.json", "loop-template/data/dev/q01.json",
                   "requirements.txt", "pytest.ini", "docs/public/README.md", "tools/demo.py", "LICENSE"}
    assert pex.MARKER not in got
    assert (out / "server.py").read_bytes() == b"print('hello')\n"


def test_with_v1_adds_the_tkinter_app(repo, out):
    pex.export(repo, "HEAD", out, markers(), with_v1=True)
    assert {"main.py", "modules/clock.py", "theme.py"} <= files_in(out)


def test_without_v1_the_tkinter_app_stays_out(repo, out):
    pex.export(repo, "HEAD", out, markers())
    assert not {"main.py", "modules/clock.py", "theme.py"} & files_in(out)


def test_working_tree_changes_never_go_out(repo, out):
    write(repo, {"core/store.py": "CHANGED = 1\n", "core/local_only.py": "NOT COMMITTED\n"})
    pex.export(repo, "HEAD", out, markers())
    assert (out / "core/store.py").read_text(encoding="utf-8").startswith("VALUE = 1")
    assert not (out / "core/local_only.py").exists()


def test_an_older_commit_is_exported_as_it_was(repo, out):
    first = git(repo, "rev-parse", "HEAD")
    commit(repo, {"core/later.py": "X = 3\n"})
    pex.export(repo, first, out, markers())
    assert not (out / "core/later.py").exists()


@pytest.mark.parametrize("path", ["core/store.db", "core/calendar.ics", "tests/a.sqlite-wal", "core/.npmrc",
                                  "tests/credentials-x.json", "core/deadlines.txt", "tests/dashboard-settings.json", "core/a.tsafe-1",
                                  "core/app.key", "tools/cert.pem", "core/.env", "core/.env.local",
                                  "tests/id_ed25519", "core/lessons.md", "tests/data/private/x.txt",
                                  "frontend/.claude/x.txt", "core/layouts.json", "tools/pipeline.log",
                                  "tests/Data/Private/x.txt", "core/.Mc/x.txt", "frontend/Node_Modules/x.js",
                                  "frontend/tsconfig.tsbuildinfo"])
def test_the_never_list_wins_inside_allowed_folders(repo, out, path):
    commit(repo, {path: "secret-ish\n"})
    result = pex.export(repo, "HEAD", out, markers())
    assert path not in files_in(out)
    assert path in result.never
    assert result.code == pex.EXIT_OK


def test_fixture_shaped_names_are_not_on_the_never_list():
    for path in ["tests/fixtures/deadlines_mixed.txt", "tests/fixtures/deadlines_archive_sample.txt",
                 "core/settings_view.py", "frontend/src/layouts/grid.ts"]:
        assert pex.allowed(path, False), path


def test_a_symlink_is_never_copied(repo, out):
    target = repo / "core" / "target.txt"
    target.write_text("target\n", encoding="utf-8")
    oid = git(repo, "hash-object", "-w", str(target))
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},core/link")
    git(repo, "commit", "-q", "-m", "link")
    result = pex.export(repo, "HEAD", out, markers())
    assert not (out / "core" / "link").exists()
    assert result.skipped_links == 1


# --- refusals ----------------------------------------------------------------------------------------------------------
def test_out_inside_the_repository_is_refused(repo):
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, "HEAD", repo / "build" / "public", markers())
    assert err.value.code == pex.EXIT_REFUSED
    assert not (repo / "build").exists()


def test_out_inside_the_main_checkout_is_refused_from_a_worktree(repo, tmp_path):
    wt = repo / ".claude" / "worktrees" / "wt1"
    git(repo, "worktree", "add", "-q", "--detach", str(wt))
    with pytest.raises(pex.Refused) as err:
        pex.export(wt, "HEAD", repo / "public", markers())  # outside the worktree, inside the main checkout
    assert err.value.code == pex.EXIT_REFUSED
    assert pex.export(wt, "HEAD", tmp_path / "fine", markers()).code == pex.EXIT_OK


def test_a_non_empty_out_is_refused(repo, out):
    out.mkdir()
    (out / "old.txt").write_text("x", encoding="utf-8")
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, "HEAD", out, markers())
    assert err.value.code == pex.EXIT_REFUSED
    assert files_in(out) == {"old.txt"}


def test_an_empty_out_folder_is_accepted(repo, out):
    out.mkdir()
    assert pex.export(repo, "HEAD", out, markers()).code == pex.EXIT_OK


def test_out_that_is_a_file_is_refused(repo, out):
    out.write_text("x", encoding="utf-8")
    with pytest.raises(pex.Refused):
        pex.export(repo, "HEAD", out, markers())


@pytest.mark.parametrize("rev", ["no-such-rev", "--output=x"])
def test_an_unknown_commit_is_refused(repo, out, rev):
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, rev, out, markers())
    assert err.value.code == pex.EXIT_REFUSED


# --- rewrites ----------------------------------------------------------------------------------------------------------
def test_the_spare_pc_names_are_rewritten_and_counted(repo, out):
    root = "C:" + SEP * 2 + "Users" + SEP * 2 + ACCOUNT + SEP * 2 + "mc-runner"
    commit(repo, {"tools/remote_tests.py": f'HOST = "{HOST}"\nROOT = "{root}"\nWHO = "{ACCOUNT}"\n'
                                     'SCP = "C:/Us' + f'ers/{ACCOUNT}/mc-runner"\n'})
    result = pex.export(repo, "HEAD", out, markers())
    text = (out / "tools/remote_tests.py").read_text(encoding="utf-8")
    assert result.code == pex.EXIT_OK, result.scan.counts
    assert HOST not in text and ACCOUNT not in text and "Users" not in text
    assert 'HOST = "spare-pc"' in text and 'WHO = "runner"' in text
    assert "C:" + SEP * 2 + "mc-runner" in text and '"C:/mc-runner"' in text
    assert result.rewrites == {"spare PC root": 2, "spare PC host": 1, "spare PC account": 1}


def test_a_binary_file_is_never_rewritten(repo, out):
    data = b"\x00\x01" + HOST.encode() + b"\xff"
    commit(repo, {"tools/remote_tests.py": data})  # a rewrite file, but not text
    result = pex.export(repo, "HEAD", out, markers())
    assert (out / "tools/remote_tests.py").read_bytes() == data
    assert result.scan.counts == {"spare-pc": 1}  # still scanned


def test_rewrites_touch_only_the_runner_files_and_the_scan_blocks_the_rest(repo, out):
    commit(repo, {"core/other.py": f'HOST = "{HOST}"\n', "tests/test_remote_tests_x.py": f'H = "{HOST}"\n'})
    result = pex.export(repo, "HEAD", out, markers())
    assert (out / "core/other.py").read_text(encoding="utf-8") == f'HOST = "{HOST}"\n'
    assert (out / "tests/test_remote_tests_x.py").read_text(encoding="utf-8") == 'H = "spare-pc"\n'
    assert result.rewrites == {"spare PC host": 1}
    assert result.scan.files == {"spare-pc": ["core/other.py"]}


# --- the scan: each rule finds its plant -------------------------------------------------------------------------------
@pytest.mark.parametrize("rule,body", [
    ("name", f"author = '{NAME}'\n"),
    ("name", "author = 'quill.marrowby'\n"),
    ("name", "author = 'QuillMarrowby'\n"),
    ("email", f"mail = '{EMAIL}'\n"),
    ("email", "who = 'QMARROWBY'\n"),
    ("windows-user", f"user = '{USER}'\n"),
    ("computer-name", f"pc = '{COMPUTER.lower()}'\n"),
    ("other-project", f"see ../{PROJECT}/x\n"),
    ("parent-folder", f"in {PARENT}\n"),
    ("marker", f"word {EXTRA}\n"),
    ("home-path", HOME_WIN + "\n"),
    ("home-path", HOME_ESCAPED + "\n"),
    ("home-path", HOME_GITBASH + "\n"),
    ("home-path", HOME_LINUX + "\n"),
    ("secret:openai_style", f"k = '{FAKE_KEY}'\n"),
    ("secret:github_token", f"k = '{FAKE_GH}'\n"),
    ("secret:pem_header", KEY_HEADER + "\n"),
    ("secret:pem_header", "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----\n"),
    ("name", "author = 'Marrowby Quill'\n"),
    ("name", "signed: Marrowby\n"),
    ("windows-user", f"user = '{USER}2024'\n"),
    ("windows-user", f"pc = '{USER}Desk'\n"),
    ("windows-user", f"home = '{HOMEDIR}'\n"),
    ("home-path", "/c/us" + "ers/otherperson\n"),
    ("home-path", "file:///C%3A" + "%5CUsers%5Cotherperson%5Cx\n"),
    ("home-path", "C:" + SEP + "Documents and Settings" + SEP + "otherperson\n"),
    ("secret:openai_style", "k = 'sk-" + "proj-" + "Ab_c-" * 8 + "'\n"),
    ("secret:github_token", "k = 'github" + "_pat_" + "A1" * 15 + "'\n"),
    ("secret:aws_key_id", "k = 'AK" + "IA" + "ABCDEFGHIJKLMNOP'\n"),
    ("secret:aws_key_id", "k = 'AS" + "IA" + "ABCDEFGHIJKLMNOP'\n"),
    ("secret:google_api_key", "k = 'AI" + "za" + "x" * 35 + "'\n"),
    ("secret:slack_token", "k = 'xo" + "xb-" + "1234567890ab'\n"),
    ("secret:jwt", "k = 'ey" + "J" + "a" * 12 + ".ey" + "J" + "b" * 12 + ".sig'\n"),
    ("secret:hex_run", f"sha = '{RANDOM_HEX}'\n"),
    ("secret:long_token", f"blob = '{RANDOM_B64}'\n"),
    ("secret:bearer", "h = 'Authorization: Bea" + "rer abcd1234efgh'\n"),
    ("secret:password_pair", "pass" + 'word = "s3cretValue9"\n'),
    ("secret:password_pair", '{"api_' + 'key": "k3y-abcdefg"}\n'),
    ("secret:putty_key", "PuTTY-" + "User-Key-File-3: ssh-ed25519\n"),
    ("name", "author = 'Ｑｕｉｌｌ Ｍａｒｒｏｗｂｙ'\n"),  # full-width
    ("windows-user", f"user = '{USER[:3]}​{USER[3:]}'\n"),  # a zero-width space inside
    ("github-login", "mail = '4242+" + "anyone@users." + "noreply.github.com'\n"),
    ("github-login", "mail = 'anyone@users." + "noreply.github.com'\n"),
])
def test_each_content_rule_blocks_its_plant(repo, out, rule, body):
    commit(repo, {"core/planted.py": body})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.code == pex.EXIT_FOUND
    assert set(result.scan.counts) == {rule}
    assert result.scan.files[rule] == ["core/planted.py"]
    assert (out / pex.MARKER).exists()


def test_a_file_name_is_scanned_too(repo, out):
    commit(repo, {f"core/{USER}_notes.py": "X = 1\n"})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.counts == {"windows-user": 1}


def test_json_data_outside_fixtures_blocks(repo, out):
    commit(repo, {"core/data/export.json": "{}\n", "frontend/src/x/__fixtures__/y.json": "{}\n",
                  "tests/fixtures/z.json": "{}\n"})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.files == {"json-data": ["core/data/export.json"]}


def test_a_large_binary_blocks_and_a_large_text_does_not(repo, out):
    commit(repo, {"frontend/public/big.bin": b"\x00" * (pex.BIG_BINARY + 1),
                  "frontend/public/small.bin": b"\x00" * 1000,
                  "core/big.txt": "a" * (pex.BIG_BINARY + 10)})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.files == {"large-binary": ["frontend/public/big.bin"]}


@pytest.mark.parametrize("rule,path", [("never-list","core/server.pem"), ("never-list","core/.env"),
                                       ("never-list","core/id_rsa"), ("personal-file", "core/deadlines.txt"),
                                       ("personal-file", "core/gcp-key.json"), ("never-list", "docs/briefs/x.md"),
                                       ("never-list", "core/.Claude/x.txt"), ("never-list", "core/journal.md"),
                                       ("never-list", "frontend/tsconfig.tsbuildinfo")])
def test_name_rules_block_files_that_slipped_past_the_never_list(tmp_path, rule, path):
    """The never list keeps these out of an export; the scan is the second guard on the written folder."""
    folder = tmp_path / "tree"
    write(folder, {path: "x\n", "core/fine.py": "X = 1\n"})
    result = pex.scan_tree(folder, pex.marker_rules(markers()))
    assert rule in result.counts and result.files[rule] == [path]
    assert all(files == [path] for files in result.files.values())


def test_short_or_empty_markers_are_ignored(repo, out):
    commit(repo, {"core/a.py": "ab = 1\nx = 'q'\ny = 'abc'\n"})  # a sibling folder name under 4 letters is skipped
    result = pex.export(repo, "HEAD", out, markers(user="ab", computer="", name="q", projects=["ab", "abc"]))
    assert result.code == pex.EXIT_OK


def test_a_marker_inside_a_longer_word_does_not_block(repo, out):
    commit(repo, {"core/a.py": f"x{USER}y = 1\n"})
    assert pex.export(repo, "HEAD", out, markers()).code == pex.EXIT_OK


def test_an_api_users_path_is_not_a_home_folder(repo, out):
    commit(repo, {"core/a.py": "URL = 'https://api.example.com/users/me'\n"})
    assert pex.export(repo, "HEAD", out, markers()).code == pex.EXIT_OK


def test_the_one_neutral_test_account_passes_in_every_home_form(repo, out):
    n = pex.NEUTRAL_ACCOUNT
    body = "\n".join(["C:" + SEP + "Users" + SEP + n + SEP + "x", "C:" + SEP * 2 + "Users" + SEP * 2 + n.upper(),
                      "c:/us" + f"ers/{n.capitalize()}/p", "/c/Us" + f"ers/{n}/p", "/ho" + f"me/{n}", "/Us" + f"ers/{n}",
                      "file:///C%3A" + f"%5CUsers%5C{n}%5Cx", "C:" + SEP + "Users" + SEP + n + " test" + SEP + "x"])
    commit(repo, {"core/paths.py": body + "\n"})
    assert pex.export(repo, "HEAD", out, markers()).code == pex.EXIT_OK


@pytest.mark.parametrize("body", ["C:" + SEP + "Users" + SEP + pex.NEUTRAL_ACCOUNT + "2" + SEP + "x",
                                  "/ho" + "me/x" + pex.NEUTRAL_ACCOUNT, "/c/Us" + "ers/", "/ho" + "me/.claude/x"])
def test_any_other_home_account_still_blocks(repo, out, body):
    commit(repo, {"core/paths.py": body + "\n"})
    result = pex.export(repo, "HEAD", out, markers())
    assert set(result.scan.counts) == {"home-path"}


@pytest.mark.parametrize("name,skipped", [("test", True), ("TEST", True), ("Test", True), ("tests", False),
                                          ("mc-loop-calendar", True), ("MC-Loop-x", True), ("mc-loop", False),
                                          ("mc-desk", True), ("mc-desktop", False), (PROJECT, False),
                                          ("AppData", True), ("appdata", True), ("AppDataX", False),
                                          ("Dashboard Project", True), ("dashboard project", True),
                                          ("Dashboard Projects", False), ("Dashboard", False),
                                          ("mc-demo", True), ("MC-Demo", True), ("mc-demos", False)])
def test_the_reviewed_sibling_skip_list(name, skipped):
    assert pex.sibling_skipped(name) is skipped
    names = [p for rule, rx in pex.marker_rules(markers(projects=[name])) if rule == "other-project"
             for p in [rx]]
    assert (not names) is skipped


def test_the_marker_file_is_written_before_the_files(repo, out, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("write crashed")
    monkeypatch.setattr(pex, "apply_rewrites", broken)  # the first file fails
    with pytest.raises(RuntimeError):
        pex.export(repo, "HEAD", out, markers())
    assert files_in(out) == {pex.MARKER}


def test_utf16_text_is_scanned(repo, out):
    body = (HOME_WIN + " " + EXTRA + "\n").encode("utf-16")  # with a byte-order mark, as PowerShell writes it
    commit(repo, {"tools/notes.txt": body, "tools/be.txt": b"\x01" + (" " + EXTRA).encode("utf-16-be")})  # odd offset
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.files.get("home-path") == ["tools/notes.txt"]
    assert sorted(result.scan.files["marker"]) == ["tools/be.txt", "tools/notes.txt"]


def test_a_case_collision_is_refused(repo, out):
    oid = git(repo, "hash-object", "-w", str(repo / "server.py"))
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{oid},core/Store.py")
    git(repo, "commit", "-q", "-m", "case")
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, "HEAD", out, markers())
    assert err.value.code == pex.EXIT_REFUSED and not out.exists()


# --- markers derived at run time ---------------------------------------------------------------------------------------
def test_markers_come_from_git_config_the_environment_and_sibling_folders(repo):
    git(repo, "config", "user.name", NAME)
    git(repo, "config", "user.email", EMAIL)
    (repo.parent / PROJECT).mkdir()
    (repo.parent / "loose-file.txt").write_text("x", encoding="utf-8")
    got = pex.derive_markers(repo, {"USERNAME": USER, "COMPUTERNAME": COMPUTER}, [EXTRA])
    assert (got.name, got.email, got.user, got.computer) == (NAME, EMAIL, USER, COMPUTER)
    assert got.projects == [PROJECT]  # folders only, never the repo itself
    assert got.parent == "parent" and got.extra == [EXTRA]
    host, account = pex.spare_pc()
    assert (got.spare_host, got.spare_account) == (host, account) and host
    if not account:  # the export rewrites the runner root (REWRITE_FILES); tests/test_needs.py pins it here
        pytest.skip("needs the spare PC's runner account, which this copy rewrites out")


def test_markers_include_the_home_folder_and_every_past_author(repo):
    git(repo, "config", "user.name", NAME)  # made-up values, so a failure message never shows the machine's own
    git(repo, "config", "user.email", EMAIL)
    git(repo, "-c", "user.name=Old Penname", "-c", "user.email=old.pen@example.org", "commit", "-q",
        "--allow-empty", "-m", "old", "--author", "Old Penname <old.pen@example.org>")
    git(repo, "commit", "-q", "--allow-empty", "-m", "bot", "--author", "Helper Bot <noreply@anthropic.com>")
    got = pex.derive_markers(repo, {}, home=Path("Z:/") / HOMEDIR)
    assert got.home == HOMEDIR
    assert ("Old Penname", "old.pen@example.org") in got.history
    assert ("t", "t@example.invalid") in got.history  # the fixture's committer
    assert not any("anthropic" in email for _, email in got.history)  # a co-author bot names no person
    assert "Helper Bot" not in {name for name, _ in got.history}  # neither by its address nor by its name


def test_a_past_author_blocks(repo, out):
    commit(repo, {"core/a.py": "# by Old Penname, old.pen@example.org\n"})
    result = pex.export(repo, "HEAD", out, markers(history=[("Old Penname", "old.pen@example.org")]))
    assert set(result.scan.counts) == {"history", "history-email"}


def test_the_spare_pc_account_is_read_from_the_runner_root(monkeypatch):
    class Fake:
        DEFAULT_HOST = HOST
        DEFAULT_ROOT = "D:" + SEP + "Users" + SEP + ACCOUNT + SEP + "runner-dir"
    monkeypatch.setattr(pex, "_remote_tests", lambda: Fake)
    assert pex.spare_pc() == (HOST, ACCOUNT)


# --- the command line and its report -----------------------------------------------------------------------------------
def cli(repo: Path, *args: str) -> int:
    git(repo, "config", "user.name", NAME)
    git(repo, "config", "user.email", EMAIL)
    return pex.main(list(args), repo=repo, env={"USERNAME": USER, "COMPUTERNAME": COMPUTER})


def test_the_report_never_holds_the_matched_text(repo, tmp_path, capsys):
    (repo.parent / PROJECT).mkdir()
    body = "\n".join([NAME, EMAIL, USER, COMPUTER, PROJECT, EXTRA, HOME_WIN, FAKE_KEY, FAKE_GH, KEY_HEADER])
    commit(repo, {"core/planted.py": body})
    report = tmp_path / "scan.txt"
    words = tmp_path / "words.txt"
    words.write_text(EXTRA + "\n", encoding="utf-8")
    code = cli(repo, "--out", str(tmp_path / "export"), "--report", str(report), "--markers-file", str(words))
    printed = capsys.readouterr().out
    assert code == pex.EXIT_FOUND
    text = report.read_text(encoding="utf-8")
    assert text == printed
    for rule in ("name", "email", "windows-user", "computer-name", "other-project", "marker", "home-path",
                 "secret:openai_style", "secret:github_token", "secret:pem_header"):
        assert f"  {rule}: " in text, rule
    assert "core/planted.py" in text
    assert "sibling folder names checked: 1 (0 on the reviewed skip list)" in text  # a count, never the name
    lowered = text.lower()
    for planted in PLANTED:
        assert planted.lower() not in lowered, planted
    assert str(tmp_path).lower() not in lowered  # nor the export folder (a home path on the real machine)


def test_the_cli_exits_zero_on_a_clean_export(repo, tmp_path, capsys):
    assert cli(repo, "--out", str(tmp_path / "export")) == pex.EXIT_OK
    assert "scan: clean" in capsys.readouterr().out


def test_the_cli_refuses_out_inside_the_repo_with_its_exit_code(repo, capsys):
    assert cli(repo, "--out", str(repo / "public")) == pex.EXIT_REFUSED
    assert "outside the repository" in capsys.readouterr().err


def test_a_private_word_in_a_file_name_is_withheld_in_the_report(repo, tmp_path, capsys):
    commit(repo, {f"core/{USER}_notes.py": "X = 1\n"})
    code = cli(repo, "--out", str(tmp_path / "export"))
    printed = capsys.readouterr().out
    assert code == pex.EXIT_FOUND
    assert "core/<withheld:windows-user>_notes.py" in printed
    assert USER not in printed.lower()


def test_a_relative_out_inside_the_repo_is_refused(repo, monkeypatch):
    monkeypatch.chdir(repo / "core")
    assert cli(repo, "--out", "../public") == pex.EXIT_REFUSED
    assert not (repo / "public").exists()


def test_a_report_inside_out_is_refused(repo, tmp_path):
    out = tmp_path / "export"
    assert cli(repo, "--out", str(out), "--report", str(out / "scan.txt")) == pex.EXIT_REFUSED
    assert not out.exists()


def test_the_cli_with_v1_flag(repo, tmp_path):
    cli(repo, "--out", str(tmp_path / "e1"), "--with-v1")
    cli(repo, "--out", str(tmp_path / "e2"))
    assert (tmp_path / "e1" / "main.py").exists() and not (tmp_path / "e2" / "main.py").exists()


# --- fix round 2: secrets with redact.py's rules (M2) ------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    "tok" + "en = make_token()\n",  # code, not a secret
    "TOKEN_FILE = " + '"upload-token"\n',  # a file name, no digit
    "api_" + 'key: "<your key here1>"\n',  # a placeholder
    "sec" + 'ret = "[redacted]9"\n',  # a placeholder
    "pass" + 'word = "abc12"\n',  # too short
    "tok" + "en_count = total1234\n",  # not a quoted literal
    "tok" + 'en_url = "https://x1.example.com/a"\n',  # a URL
    "tok" + 'en_url = "https://intranet1/x"\n',  # a URL with no dot
    "contact: dev" + "@example.com\n",  # an example address: redact's email rule is left out
    "basic settings and basic authentication\n",  # ordinary English: redact's basic-auth rule is left out
    "ids = '0123456789abcdef'\n",  # short hex
    "x = '" + "a" * 64 + "'\n",  # a long run with no randomness
])
def test_code_and_ordinary_text_pass_the_secret_rules(repo, out, body):
    commit(repo, {"core/fine.py": body})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.clean, result.scan.counts


def test_a_full_private_key_block_counts_by_its_two_lines(repo, out):
    commit(repo, {"core/k.txt": KEY_HEADER + "\nMIIabc\n-----END " + "RSA PRIVATE KEY-----\n"})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.counts == {"secret:pem_header": 2}


def test_the_secret_rules_are_redacts_own():
    assert set(pex.SCAN_SECRET_RULES) == set(pex.REDACT.RULE_NAMES) - set(pex.SECRET_RULES_SKIPPED)
    assert set(pex.SECRET_RULES_SKIPPED) == {"basic_auth", "pem_block"}


def test_a_plain_match_counts_once_not_once_per_form(repo, out):
    commit(repo, {"core/a.py": f"u = '{USER}'  # a%20b ｘ\n"})  # an escape and a full-width letter: four forms
    assert pex.export(repo, "HEAD", out, markers()).scan.counts == {"windows-user": 1}


def json_string(value: str) -> str:
    return '{"v": "' + value.replace("\\", "\\\\") + '"}\n'


VECTORS = "frontend/src-tauri/src/signing_vectors.json"


def test_the_reviewed_test_vector_exemption_is_narrow(repo, out):
    assert VECTORS in pex.SECRET_EXEMPT
    commit(repo, {VECTORS: '{"key": "' + RANDOM_HEX + '", "mac": "' + RANDOM_B64 + '"}\n',
                  "core/same.txt": '{"key": "' + RANDOM_HEX + '"}\n'})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.files == {"secret:hex_run": ["core/same.txt"]}  # the same value elsewhere still blocks


# The reviewed allow lists, pinned exactly (public-export fix round 4): any addition, removal or widened rule is a
# visible, reviewed change here. Paths that would themselves look like a secret are written in pieces.
ICONS = "frontend/src-tauri/icons/"
PINNED_SECRET_EXEMPT = {
    "frontend/src-tauri/src/signing_vectors.json": ("hex_run", "long_token"),
    "frontend/pnpm-lock.yaml": ("long_token",),
    "frontend/src-tauri/Cargo.lock": ("hex_run", "long_token"),
    "tests/presence_vectors.json": ("hex_run", "long_token"),
    "frontend/src/security/demoPresenceKey.ts": ("hex_run", "long_token"),
    "frontend/src/loops/__fixtures__/lineage.json": ("hex_run", "long_token"),
    "frontend/src/loops/__fixtures__/loops.json": ("hex_run", "long_token"),
    "frontend/src/loops/__fixtures__/realistic.json": ("hex_run", "long_token"),
    "frontend/src/timeline/__fixtures__/realistic.json": ("hex_run", "long_token"),
    "tests/fixtures/bbc_world.xml": ("long_token",),
    "frontend/src-tauri/Cargo.toml": ("long_token",),
    "frontend/src-tauri/tauri.conf.json": ("email",),
    ICONS + "128x128" "@2x.png": ("email",),
    **{ICONS + "Square" + f"{n}x{n}" + "Logo.png": ("long_token",) for n in (30, 71, 89, 107, 142, 150, 284, 310)},
}
PINNED_SIBLING_SKIP = ("test", "mc-loop-*", "mc-desk", "AppData", "Dashboard Project", "mc-demo")


def test_the_secret_exemptions_are_exactly_the_reviewed_list():
    assert pex.SECRET_EXEMPT == PINNED_SECRET_EXEMPT
    for path, rules in pex.SECRET_EXEMPT.items():
        assert "*" not in path and not path.endswith("/")  # one file each, never a folder or a pattern
        assert set(rules) <= {"hex_run", "long_token", "email"}  # never a key header, password or provider key rule
        assert len(set(rules)) == len(rules)


def test_the_sibling_skip_list_is_exactly_the_reviewed_list():
    assert pex.SIBLING_SKIP == PINNED_SIBLING_SKIP


def test_the_app_config_email_exemption_covers_only_the_icon_name():
    """tauri.conf.json is exempt from the email rule only because its icon list names the @2x icon: any other "@" (a
    publisher or contact address added later) fails here, so the exemption cannot hide one (fix round 4 review)."""
    conf = ROOT / "frontend" / "src-tauri" / "tauri.conf.json"
    if not conf.is_file():
        pytest.skip("no frontend folder in this copy")
    text = conf.read_text(encoding="utf-8")
    assert text.count("@") == 1 and text.count('"icons/128x128' '@2x.png"') == 1


def test_an_exemption_covers_only_its_own_file_and_rules(repo, out):
    """The new entries: the same shape in a neighbouring file, or another rule in the exempt file, still blocks."""
    icon = ICONS + "Square30x30Logo.png"
    commit(repo, {"tests/fixtures/bbc_world.xml": RANDOM_B64 + "\n", "tests/fixtures/other.xml": RANDOM_B64 + "\n",
                  icon: b"\x89PNG\r\n\x1a\n" + ("x " + RANDOM_HEX).encode()})
    result = pex.export(repo, "HEAD", out, markers())
    shown = pex.REDACT.REPLACEMENT + ".png"  # the icon's own path reads as a token, so the summary withholds it
    assert result.scan.files == {"secret:long_token": ["tests/fixtures/other.xml"], "secret:hex_run": [shown]}


@pytest.mark.parametrize("extra,rule", [(KEY_HEADER, "secret:pem_header"), (EXTRA, "marker"),
                                        ("C:" + SEP + "Users" + SEP + "otherperson", "home-path")])
def test_the_exempt_file_still_blocks_on_other_rules(repo, out, extra, rule):
    commit(repo, {VECTORS: json_string(RANDOM_HEX + " " + extra)})
    result = pex.export(repo, "HEAD", out, markers())
    assert set(result.scan.counts) == {rule}


def test_a_secret_in_a_file_name_is_withheld_in_the_report(repo, tmp_path, capsys):
    commit(repo, {f"core/{RANDOM_HEX}.txt": "x\n"})
    assert cli(repo, "--out", str(tmp_path / "export")) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "secret:hex_run: 1 in 1 files" in printed and RANDOM_HEX not in printed


# --- fix round 2: the last scan of a hand-edited folder (M3) -----------------------------------------------------------
def test_scan_only_passes_a_fresh_clean_export(repo, tmp_path, capsys):
    folder = tmp_path / "export"
    assert cli(repo, "--out", str(folder)) == pex.EXIT_OK
    assert "--scan-only" in capsys.readouterr().out  # the next step is named
    assert cli(repo, "--scan-only", str(folder)) == pex.EXIT_OK
    printed = capsys.readouterr().out
    assert "scan: clean" in printed and "next: " in printed and str(tmp_path).lower() not in printed.lower()


def test_scan_only_blocks_a_hand_edit(repo, tmp_path, capsys):
    folder = tmp_path / "export"
    cli(repo, "--out", str(folder))
    (folder / "docs" / "public" / "README.md").write_text(f"by {EMAIL}\n", encoding="utf-8")
    assert cli(repo, "--scan-only", str(folder)) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "email: 2 in 1 files" in printed and EMAIL not in printed  # the address and its local part


def test_scan_only_blocks_a_folder_still_marked_incomplete(tmp_path, repo, capsys):
    folder = tmp_path / "half"
    write(folder, {"core/fine.py": "X = 1\n", pex.MARKER: "x\n"})
    assert cli(repo, "--scan-only", str(folder)) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "incomplete mark: present" in printed and "scan: clean" in printed


def test_scan_only_reads_names_and_skips_the_public_repos_git_folder(tmp_path):
    folder = tmp_path / "pub"
    folder.mkdir()
    git(folder, "init", "-q")  # a real repository with no commits yet: its .git folder is read only through git
    write(folder, {".git/notes.txt": f"{NAME}\n", "core/fine.py": "X = 1\n"})
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.code == pex.EXIT_OK and outcome.scan.scanned == 1
    write(folder, {f"core/{USER}.py": "X = 1\n", "core/.git/x": NAME})  # only the top-level one is skipped
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.scan.files == {"windows-user": ["core/<withheld:windows-user>.py"], "name": ["core/.git/x"]}


def test_scan_only_refuses_a_missing_folder(repo, tmp_path):
    assert cli(repo, "--scan-only", str(tmp_path / "nothing")) == pex.EXIT_REFUSED


def test_scan_only_and_out_together_or_neither_is_an_error(repo, tmp_path):
    for args in ([], ["--out", str(tmp_path / "a"), "--scan-only", str(tmp_path)]):
        with pytest.raises(SystemExit) as err:
            cli(repo, *args)
        assert err.value.code == 2


def test_a_scan_only_report_inside_the_folder_is_refused(repo, tmp_path):
    folder = tmp_path / "pub"
    folder.mkdir()
    assert cli(repo, "--scan-only", str(folder), "--report", str(folder / "r.txt")) == pex.EXIT_REFUSED


# --- fix round 2: names (S4) --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,bad", [("core/trail./x.py", True), ("core/x.py.", True), ("core/x .py ", True),
                                      ("core/a:b.py", True), ("core/a\\b.py", True), ("core/.hidden.py", False),
                                      ("core/a b.py", False), ("core/x.py", False)])
def test_names_windows_would_change(path, bad):
    assert pex.bad_name(path) is bad


@pytest.mark.parametrize("path", ["core/x.py.", "core/x.py ", "core/a:b.py"])
def test_a_commit_with_a_name_windows_would_change_is_refused(repo, out, path):
    oid = git(repo, "hash-object", "-w", str(repo / "server.py"))
    git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"100644,{oid},{path}")
    git(repo, "-c", "core.protectNTFS=false", "commit", "-q", "-m", "odd name")
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, "HEAD", out, markers())
    assert err.value.code == pex.EXIT_REFUSED and not out.exists()


# --- fix round 2: short name parts and the GitHub login (S5) -----------------------------------------------------------
@pytest.mark.parametrize("body,blocks", [("by Vex\n", True), ("Vex.\n", True), ("by vex\n", False),
                                         ("Vexing\n", False), ("VEX = 1\n", False), ("vex_1 = 2\n", False)])
def test_a_three_letter_name_part_blocks_as_a_capitalised_word(repo, out, body, blocks):
    commit(repo, {"core/a.py": body})
    result = pex.export(repo, "HEAD", out, markers(name="Vex Marrowby"))
    assert result.scan.counts == ({"name": 1} if blocks else {})


@pytest.mark.parametrize("url,logins", [
    ("https://github.com/plumtree-dev/mc.git", ["plumtree-dev"]),
    ("git@github.com:plum-org/x.git", ["plum-org"]),
    ("ssh://git@github.com/plum-org/x", ["plum-org"]),
    ("https://plumuser:tok123" + "@github.com/Plum-Org/x.git", ["Plum-Org", "plumuser"]),  # (in pieces: it blocks)
    ("https://example.org/plum/x.git", []),
])
def test_the_github_login_comes_from_the_origin_remote(repo, url, logins):
    git(repo, "config", "user.email", EMAIL)  # this repo's own made-up address, never the machine's global one
    git(repo, "remote", "add", "origin", url)
    assert pex.derive_markers(repo, {}).github == logins


def test_the_github_login_comes_from_every_remote(repo):
    git(repo, "config", "user.email", EMAIL)
    git(repo, "remote", "add", "upstream", "https://github.com/plum-up/x.git")
    git(repo, "remote", "add", "origin", "https://github.com/plum-org/x.git")
    assert pex.derive_markers(repo, {}).github == ["plum-org", "plum-up"]


def test_the_github_login_comes_from_a_noreply_address_too(repo):
    git(repo, "config", "user.email", "4242+plumlogin@users." + "noreply.github.com")
    assert pex.derive_markers(repo, {}).github == ["plumlogin"]


def test_a_past_authors_noreply_address_gives_a_login(repo):
    git(repo, "config", "user.email", EMAIL)
    git(repo, "commit", "-q", "--allow-empty", "-m", "old", "--author",
        "Old Penname <77+plumold@users." + "noreply.github.com>")
    assert pex.derive_markers(repo, {}).github == ["plumold"]


def test_no_origin_remote_means_no_login(repo):
    git(repo, "config", "user.email", EMAIL)
    assert pex.derive_markers(repo, {}).github == []


def test_the_github_login_blocks(repo, out):
    commit(repo, {"core/a.py": "see https://github.com/plumtree-dev/x\n"})
    result = pex.export(repo, "HEAD", out, markers(github=["plumtree-dev"]))
    assert result.scan.counts == {"github-login": 1}


# --- fix round 2: private words never on the command line (S6) ---------------------------------------------------------
def test_the_marker_flag_is_gone(repo, tmp_path):
    with pytest.raises(SystemExit):
        cli(repo, "--out", str(tmp_path / "e"), "--marker", EXTRA)


def test_markers_from_a_file_outside_the_repo_block(repo, tmp_path, capsys):
    commit(repo, {"core/a.py": "word = 'plumword'\nother = 'figword'\n# a comment line\n"})  # a comment is no word
    words = tmp_path / "words.txt"
    words.write_text("# a comment line\n\n  plumword  \n", encoding="utf-8")
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-file", str(words)) == pex.EXIT_FOUND
    assert "marker: 1 in 1 files" in capsys.readouterr().out


def test_markers_from_stdin_block(repo, tmp_path, monkeypatch, capsys):
    commit(repo, {"core/a.py": "word = 'figword'\n"})
    monkeypatch.setattr(sys, "stdin", io.StringIO("figword\n"))
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-stdin") == pex.EXIT_FOUND
    assert "marker: 1 in 1 files" in capsys.readouterr().out


def test_a_markers_file_inside_the_repo_or_the_folder_is_refused(repo, tmp_path):
    inside = repo / "words.txt"
    inside.write_text("plumword\n", encoding="utf-8")
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-file", str(inside)) == pex.EXIT_REFUSED
    folder = tmp_path / "pub"
    write(folder, {"w.txt": "plumword\n"})
    assert cli(repo, "--scan-only", str(folder), "--markers-file", str(folder / "w.txt")) == pex.EXIT_REFUSED
    assert not (tmp_path / "e").exists()


# --- fix round 2: sibling names as counts only (S7) --------------------------------------------------------------------
def test_sibling_names_are_counted_never_shown():
    m = markers(projects=[PROJECT, "mc-desk", "MC-Loop-x", "abc"])
    assert pex.sibling_counts(m) == (1, 2)  # "abc" is too short to be a marker at all


# --- fix round 2: the bot exemption covers the name too (S9) -----------------------------------------------------------
def test_a_bot_coauthor_is_not_a_marker_by_name(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "bot", "--author", "Plum Helper <bot@anthropic.com>")
    rules = pex.marker_rules(pex.Markers(history=pex.history(repo, "HEAD")))
    assert not any(rx.search("Plum Helper") for _, rx in rules)


# --- fix round 2: build artefacts and the .gitignore (N11, N12) --------------------------------------------------------
def test_the_exported_gitignore_keeps_only_generic_lines(repo, out):
    ignore = "# 1. Secrets\n*.pem\n.env*\nmy-private-notes.txt\n\nOld Scenes/\n__pycache__/\n  node_modules/  \n"
    commit(repo, {".gitignore": ignore, "frontend/.gitignore": "dist-ssr\nmy-private-notes.txt\n"})
    result = pex.export(repo, "HEAD", out, markers())
    lines = (out / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines == ["# Generic ignores (the public export keeps only these)", "*.pem", ".env*", "__pycache__/",
                     "node_modules/", *(line for line in pex.GITIGNORE_ALWAYS if line != "node_modules/")]
    assert result.rewrites == {"gitignore lines dropped": 2}
    assert (out / "frontend/.gitignore").read_text(encoding="utf-8") == "dist-ssr\nmy-private-notes.txt\n"


def test_a_clone_never_commits_the_files_the_app_writes_for_its_user(repo, out):
    """Security review 2026-12-06: the app writes deadlines, settings and layouts into its folder; the copy's .gitignore
    covers them (and key files) even when the private one has none of those exact lines."""
    commit(repo, {".gitignore": "*.pem\n", "server.py": "x\n"})
    pex.export(repo, "HEAD", out, markers())
    lines = set((out / ".gitignore").read_text(encoding="utf-8").splitlines())
    for name in ("deadlines.txt", "deadlines_archive.txt", "dashboard-settings.json", "dashboard-layouts.json",
                 "*.key"):
        assert name in lines, name
    assert "!deadlines.example.txt" in lines  # the shipped example stays tracked


# --- fix round 2: no traceback, ever (N13) -----------------------------------------------------------------------------
def test_any_failure_is_one_plain_line(repo, tmp_path, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise ValueError("C:" + SEP + "Users" + SEP + "otherperson" + SEP + "x")
    monkeypatch.setattr(pex, "export", broken)
    assert cli(repo, "--out", str(tmp_path / "e")) == pex.EXIT_GIT
    err = capsys.readouterr().err
    assert "ValueError" in err and "otherperson" not in err and "Traceback" not in err


# --- fix round 2: the LICENSE and the author's name allowance (the user's decisions) -----------------------------------
def test_the_license_is_mit_with_this_year_and_the_git_user_name(repo, out):
    pex.export(repo, "HEAD", out, markers())
    text = (out / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License\n")
    assert f"Copyright (c) {datetime.date.today().year} {NAME}\n" in text
    out2 = out.parent / "e2"
    pex.export(repo, "HEAD", out2, markers(), year=2031)
    assert "Copyright (c) 2031 " + NAME in (out2 / "LICENSE").read_text(encoding="utf-8")


def test_no_git_user_name_is_refused(repo, out):
    with pytest.raises(pex.Refused) as err:
        pex.export(repo, "HEAD", out, markers(name="  "))
    assert err.value.code == pex.EXIT_REFUSED and not out.exists()


NAMED_MAIL = "quill.marrowby@example.net"  # an address whose local part is a form of the name
NAMED_LOGIN = "quillmarrowby"  # a login that is the name run together


@pytest.mark.parametrize("path,body,over,rules", [
    ("README.md", f"# The dashboard\nBuilt by {NAME} (Marrowby, quill.marrowby).\n", {}, set()),
    ("LICENSE", f"Copyright (c) 2026 {NAME}\n", {}, set()),
    ("README.md", f"Mail {EMAIL}\n", {}, {"email"}),  # the name only, never the address
    ("README.md", f"{NAME}, {USER}\n", {}, {"windows-user"}),
    ("docs/public/README.md", f"Built by {NAME}\n", {}, {"name"}),  # only the top-level README
    ("core/readme.py", f"# {NAME}\n", {}, {"name"}),
    # an address, login or user name that contains the name still blocks (review round 2, finding 1)
    ("README.md", f"Mail {NAMED_MAIL}\n", {"email": NAMED_MAIL}, {"email"}),
    ("README.md", f"Mail {NAMED_MAIL}\n", {"email": "", "history": [(NAME, NAMED_MAIL)]}, {"history-email"}),
    ("README.md", f"https://github.com/{NAMED_LOGIN}/x\n", {"github": [NAMED_LOGIN]}, {"github-login"}),
    ("README.md", "4242+" + NAMED_LOGIN + "@users." + "noreply.github.com\n", {}, {"github-login"}),
    ("README.md", "user quill\n", {"user": "quill"}, {"windows-user"}),
    ("README.md", f"{NAME} " + HOME_WIN + "\n", {}, {"home-path"}),
    ("LICENSE", f"Copyright (c) 2026 {NAME} " + HOME_WIN + "\n", {}, {"home-path"}),
])
def test_the_name_allowance_is_the_name_in_readme_and_license_only(tmp_path, path, body, over, rules):
    folder = tmp_path / "pub"
    write(folder, {path: body})
    outcome = pex.scan_only(Path("."), folder, markers(**over))
    assert set(outcome.scan.counts) == rules


def test_a_past_authors_other_name_still_blocks_in_the_readme(tmp_path):
    folder = tmp_path / "pub"
    write(folder, {"README.md": f"{NAME} and Old Penname\n"})
    m = markers(history=[(NAME, EMAIL), ("Old Penname", "old.pen@example.org")])
    assert pex.scan_only(Path("."), folder, m).scan.counts == {"history": 3}  # the name, "Penname", "Old"


# --- fix round 2: a PNG's compressed text chunks (N10) -----------------------------------------------------------------
def png_chunk(kind: bytes, body: bytes) -> bytes:
    return len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")


def test_a_pngs_compressed_text_chunks_are_scanned(repo, out):
    head = pex.PNG_SIGNATURE + png_chunk(b"IHDR", b"\0" * 13)
    ztxt = png_chunk(b"zTXt", b"Comment\0\0" + zlib.compress(HOME_WIN.encode()))
    itxt = png_chunk(b"iTXt", b"Title\0\x01\0en\0\0" + zlib.compress(EXTRA.encode()))
    plain = png_chunk(b"iTXt", b"Title\0\0\0\0\0" + b"nothing here")
    commit(repo, {"frontend/public/a.png": head + ztxt + png_chunk(b"IEND", b""),
                  "frontend/public/b.png": head + itxt + plain + png_chunk(b"IEND", b"")})
    result = pex.export(repo, "HEAD", out, markers())
    assert result.scan.files == {"home-path": ["frontend/public/a.png"], "marker": ["frontend/public/b.png"]}


def test_a_broken_png_chunk_does_not_crash_the_scan():
    data = pex.PNG_SIGNATURE + png_chunk(b"zTXt", b"k\0\0not zlib") + b"\0\0"
    assert pex.png_texts(data) == ["k "]


# --- the tool's own files pass their own scan ---------------------------------------------------------------------------
@pytest.mark.parametrize("rel", ["tools/public_export.py", "tests/test_public_export.py", "core/agents/redact.py",
                                 "tools/mutants/public_export.py"])
def test_the_tools_own_files_pass_the_structural_rules(rel):
    hits = pex.scan_file(rel, (ROOT / rel).read_bytes(), pex.marker_rules(pex.Markers()))
    assert hits == {}


# --- review round 2: secrets in config files, other people's addresses, slashes ----------------------------------------
@pytest.mark.parametrize("path,body,rules", [
    ("core/app.yml", "pass" + "word: hunter2abc9\n", {"secret:password_pair"}),  # unquoted, in config
    ("core/a.py", "url = 'git" + "@github.com:plum-org/x.git'\n", set()),  # GitHub's ssh address names nobody
    ("tools/run.sh", "API_" + "KEY=abcd1234efgh5678\n", {"secret:password_pair"}),
    ("core/a.py", "API_" + "KEY=abcd1234efgh5678\n", set()),  # unquoted in code: an assignment, not a literal
    ("core/a.py", "pass" + 'word = "Ab3/xY9+zz"\n', {"secret:password_pair"}),  # base64 has slashes
    ("core/a.py", "tok" + 'en_path = "data/x1y2z3.json"\n', set()),  # a path with a file name
    ("core/a.py", "sec" + 'ret_dir = "/var1/lib2x"\n', set()),  # an absolute path
    ("core/a.py", "who = 'ann" + "@realcorp.io'\n", {"secret:email"}),  # someone's real-looking address
    ("core/a.py", "who = 'ann" + "@host.invalid'\n", set()),  # a reserved domain
    ("core/a.py", "who = 'ann" + "@mail.example'\n", set()),
])
def test_review_round_two_secret_shapes(repo, out, path, body, rules):
    commit(repo, {path: body})
    assert set(pex.export(repo, "HEAD", out, markers()).scan.counts) == rules


@pytest.mark.parametrize("path,rule", [("frontend/pnpm-lock.yaml", "long_token"),
                                       ("frontend/src-tauri/Cargo.lock", "hex_run")])
def test_the_lock_files_may_hold_their_checksums_only(repo, out, path, rule):
    value = RANDOM_B64 if rule == "long_token" else RANDOM_HEX
    commit(repo, {path: f"integrity: {value}\n"})
    assert pex.export(repo, "HEAD", out, markers()).scan.clean
    commit(repo, {path: f"integrity: {value}\nk: {FAKE_KEY}\n"})
    assert set(pex.export(repo, "HEAD", out.parent / "e2", markers()).scan.counts) == {"secret:openai_style"}


def test_a_one_word_three_letter_name_is_a_capitalised_word(repo, out):
    commit(repo, {"core/a.py": "vex = max(1, 2)\n"})
    assert pex.export(repo, "HEAD", out, markers(name="Vex")).scan.clean
    commit(repo, {"core/b.py": "# by Vex\n"})
    assert pex.export(repo, "HEAD", out.parent / "e2", markers(name="Vex")).scan.counts == {"name": 1}


def test_the_license_itself_is_scanned(repo, out):
    result = pex.export(repo, "HEAD", out, markers(extra=["Marrowby"]))  # a private word that is also in the name
    assert result.scan.files == {"marker": ["LICENSE"]}


def test_a_home_path_in_a_long_run_of_slashes_does_not_hang(repo, out):
    commit(repo, {"core/a.txt": "C:" + SEP * 60 + "nothing\n"})
    assert pex.export(repo, "HEAD", out, markers()).scan.clean


# --- review round 2: the public repository's own history --------------------------------------------------------------
def public_repo(tmp_path: Path) -> Path:
    folder = tmp_path / "pub"
    folder.mkdir()
    git(folder, "init", "-q")
    return folder


def test_scan_only_reads_the_public_repositorys_history(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": f"# {EXTRA}\n"}, PUB_NOREPLY)
    commit(folder, {"core/a.py": "# fixed\n"}, PUB_NOREPLY)  # fixed in a later commit: the old one still goes out on a push
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.code == pex.EXIT_FOUND
    assert outcome.scan.files == {"marker": [pex.HISTORY + "core/a.py"]}


def test_scan_only_reads_commit_messages(tmp_path):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": "X = 1\n"})
    git(folder, "add", "-A")
    git(folder, "-c", f"user.email={PUB_NOREPLY}", "commit", "-q", "-m", f"note for {EXTRA}")
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.scan.files == {"marker": [pex.HISTORY + "a commit message"]}


def test_a_clean_public_repository_passes(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n", "LICENSE": f"Copyright (c) 2026 {NAME}\n"}, PUB_NOREPLY)
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.code == pex.EXIT_OK and outcome.scan.scanned == 2


def test_a_blocked_scan_only_says_not_to_commit(repo, tmp_path, capsys):
    folder = tmp_path / "pub"
    write(folder, {"core/a.py": f"# {EXTRA}\n"})
    words = tmp_path / "w.txt"
    words.write_text(EXTRA + "\n", encoding="utf-8")
    assert cli(repo, "--scan-only", str(folder), "--markers-file", str(words)) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "do not commit or push it" in printed and "stays marked incomplete" not in printed


# --- review round 2: the markers file ---------------------------------------------------------------------------------
def test_a_markers_file_with_a_byte_order_mark_keeps_its_first_word(repo, tmp_path, capsys):
    commit(repo, {"core/a.py": "word = 'plumword'\n"})
    words = tmp_path / "w.txt"
    words.write_bytes(b"\xef\xbb\xbfplumword\r\n")
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-file", str(words)) == pex.EXIT_FOUND
    assert "marker: 1 in 1 files" in capsys.readouterr().out


def test_stdin_with_a_byte_order_mark_keeps_its_first_word(repo, tmp_path, monkeypatch, capsys):
    commit(repo, {"core/a.py": "word = 'figword'\n"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(chr(0xFEFF) + "figword\n"))
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-stdin") == pex.EXIT_FOUND
    assert "marker: 1 in 1 files" in capsys.readouterr().out


def test_a_too_short_private_word_is_refused_not_dropped(repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("figword\nab\n"))
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-stdin") == pex.EXIT_REFUSED
    assert "shorter than 3" in capsys.readouterr().err and not (tmp_path / "e").exists()


def test_a_missing_markers_file_is_refused(repo, tmp_path):
    assert cli(repo, "--out", str(tmp_path / "e"), "--markers-file", str(tmp_path / "none.txt")) == pex.EXIT_REFUSED


def test_a_file_error_is_one_plain_line_with_its_errno(repo, tmp_path, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise PermissionError(13, "denied", "C:" + SEP + "Users" + SEP + "otherperson")
    monkeypatch.setattr(pex, "export", broken)
    assert cli(repo, "--out", str(tmp_path / "e")) == pex.EXIT_GIT
    err = capsys.readouterr().err
    assert "PermissionError (errno 13)" in err and "otherperson" not in err


# --- planted-bug survivors of fix round 2 ------------------------------------------------------------------------------
@pytest.mark.parametrize("body", ["vexory = 1\n", "oryvex = 1\n", "ory.vex = 1\n"])
def test_a_short_name_run_together_blocks_in_either_order(repo, out, body):
    """Two 3-letter parts only block alone as capitalised words, so the run-together forms need the full-name rule,
    in both orders."""
    commit(repo, {"core/a.py": body})
    assert pex.export(repo, "HEAD", out, markers(name="Vex Ory")).scan.counts == {"name": 1}


def test_a_committer_who_never_authored_is_a_marker(repo):
    git(repo, "config", "user.name", NAME)  # made-up values, so a failure message never shows the machine's own
    git(repo, "config", "user.email", EMAIL)
    git(repo, "-c", "user.name=Plum Committer", "-c", "user.email=pc@example.org", "commit", "-q", "--allow-empty",
        "-m", "applied", "--author", "Plum Author <pa@example.org>")
    got = pex.derive_markers(repo, {}, home=Path("Z:/") / HOMEDIR)
    assert ("Plum Committer", "pc@example.org") in got.history and ("Plum Author", "pa@example.org") in got.history


# --- fix round 3: the two reviewed UI phrases (the user's decision, 2026-12-05) ----------------------------------------
SHORT = "Ma" + "x"  # the 3-letter name part, built from pieces: written whole, it would block this file's own export
SHORT_NAME = SHORT + " Zed"  # a made-up full name with that first part


def test_the_reviewed_phrase_list_is_exactly_two_phrases():
    assert pex.NAME_PHRASE_EXEMPT == (SHORT + " turns", SHORT + " items")


@pytest.mark.parametrize("body", [f"label = '{SHORT} turns'\n", f"{SHORT} items: 20\n", f"({SHORT} turns, {SHORT} items)\n",
                                  f"'{SHORT} turns'.\n"])
def test_the_two_phrases_pass_the_name_rule(repo, out, body):
    commit(repo, {"core/a.py": body})
    assert pex.export(repo, "HEAD", out, markers(name=SHORT_NAME)).scan.clean


@pytest.mark.parametrize("body,count", [
    (f"by {SHORT}\n", 1),  # the word alone
    (f"{SHORT_NAME}\n", 3),  # the full name, and each 3-letter part as a capitalised word
    (f"{SHORT}turns = 1\n", 0),  # run together it was never the capitalised word (blocks exactly as before: no)
    (f"{SHORT} turnstile\n", 1),  # not on a word boundary: no exemption
    (f"{SHORT} turns2\n", 1),
    (f"x{SHORT} turns\n", 0),  # (no capitalised word to begin with, as before)
    (f"{SHORT}  turns\n", 1),  # two spaces: not the exact phrase
    (f"{SHORT} Turns\n", 1),  # another case: not the exact phrase
    (f"{SHORT} turns by {SHORT_NAME}\n", 3),  # a full name beside the phrase still blocks
    (f"Zed {SHORT} turns\n", 1),  # the name in the other order, run into the phrase: the surname part still blocks
])
def test_everything_else_holding_the_word_blocks_as_before(repo, out, body, count):
    commit(repo, {"core/a.py": body})
    got = pex.export(repo, "HEAD", out, markers(name=SHORT_NAME)).scan.counts
    assert got == ({"name": count} if count else {})


def test_the_phrase_check_is_case_sensitive(repo, out):
    """A name part that is the phrase's second word blocks in any case: only the exact phrase is blanked."""
    commit(repo, {"core/a.py": f"{SHORT.lower()} turns\n{SHORT.upper()} TURNS\n"})
    assert pex.export(repo, "HEAD", out, markers(name="Vex Turns")).scan.counts == {"name": 2}


def test_an_address_or_login_holding_the_phrase_word_still_blocks(tmp_path):
    folder = tmp_path / "pub"
    write(folder, {"core/a.py": f"# {SHORT} turns {SHORT.lower()}zed" + "@realcorp.io\n"})
    m = markers(name=SHORT_NAME, email=SHORT.lower() + "zed" + "@realcorp.io")
    assert set(pex.scan_only(Path("."), folder, m).scan.counts) == {"email", "secret:email", "name"}  # name: run together


def test_the_phrase_exemption_covers_past_authors_and_commit_messages(tmp_path):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": f"limit = '{SHORT} items'\n"})
    git(folder, "add", "-A")
    git(folder, "-c", f"user.email={PUB_NOREPLY}", "commit", "-q", "-m", f"rename {SHORT} turns")
    m = markers(name="", email="", history=[(SHORT_NAME, "mz@example.org")])
    assert pex.scan_only(Path("."), folder, m).code == pex.EXIT_OK


# --- fix round 3: the public repository's commit identity (the planner's decision) ------------------------------------
OTHER_NOREPLY = "77+plumother@users." + "noreply.github.com"


def test_commits_with_the_expected_noreply_address_pass(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"}, PUB_NOREPLY)
    commit(folder, {"core/a.py": "X = 2\n"}, PUB_NOREPLY)
    assert pex.scan_only(Path("."), folder, markers()).code == pex.EXIT_OK


def test_each_commit_with_another_address_counts_once(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"})  # the helper's own t@example.invalid, author and committer
    commit(folder, {"core/a.py": "X = 2\n"}, OTHER_NOREPLY)  # someone's noreply address, but not the expected one
    commit(folder, {"core/a.py": "X = 3\n"}, PUB_NOREPLY)
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.code == pex.EXIT_FOUND
    assert outcome.scan.counts == {"commit-identity": 2}
    assert outcome.scan.files == {"commit-identity": [pex.HISTORY + "a commit's author or committer address"]}


def test_the_committer_is_checked_too(tmp_path):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": "X = 1\n"})
    git(folder, "add", "-A")
    git(folder, "-c", "user.email=pc@example.org", "commit", "-q", "-m", "c", "--author", f"Plum <{PUB_NOREPLY}>")
    assert pex.scan_only(Path("."), folder, markers()).scan.counts == {"commit-identity": 1}


def test_the_author_is_checked_too(tmp_path):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": "X = 1\n"})
    git(folder, "add", "-A")
    git(folder, "-c", f"user.email={PUB_NOREPLY}", "commit", "-q", "-m", "c", "--author", "Plum <pa@example.org>")
    assert pex.scan_only(Path("."), folder, markers()).scan.counts == {"commit-identity": 1}


def test_the_address_must_match_exactly(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"}, PUB_NOREPLY.upper())
    assert pex.scan_only(Path("."), folder, markers()).scan.counts == {"commit-identity": 1}


def test_no_expected_address_blocks_with_one_plain_line(repo, tmp_path, capsys):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"}, PUB_NOREPLY)
    commit(folder, {"core/a.py": "X = 2\n"}, PUB_NOREPLY)
    outcome = pex.scan_only(Path("."), folder, markers(noreply=""))
    assert outcome.code == pex.EXIT_FOUND and outcome.scan.counts == {"commit-identity": 1}
    assert outcome.scan.files == {"commit-identity": [pex.NO_EXPECTED]}
    # cli() sets a plain user.email and the repo's past authors hold no noreply address: none can be worked out
    assert cli(repo, "--scan-only", str(folder)) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "no expected GitHub noreply address" in printed and "plumpub" not in printed


def test_a_repository_with_no_commits_yet_needs_no_expected_address(tmp_path):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": "X = 1\n"})
    assert pex.scan_only(Path("."), folder, markers(noreply="")).code == pex.EXIT_OK


def test_the_report_never_shows_the_address_or_the_name(repo, tmp_path, capsys):
    folder = public_repo(tmp_path)
    write(folder, {"core/a.py": "X = 1\n"})
    git(folder, "add", "-A")
    git(folder, "-c", "user.name=Plum Wrongname", "-c", "user.email=plum.wrong@example.org", "commit", "-q", "-m", "c")
    words = tmp_path / "w.txt"
    words.write_text(PUB_NOREPLY + "\n", encoding="utf-8")
    assert cli(repo, "--scan-only", str(folder), "--markers-file", str(words)) == pex.EXIT_FOUND
    printed = capsys.readouterr().out
    assert "commit-identity: 1 in 1 files" in printed
    assert not any(w in printed for w in ("plum.wrong", "Wrongname", "plumpub", "example.org"))


def test_the_expected_address_comes_from_the_private_words_first(repo):
    git(repo, "config", "user.email", OTHER_NOREPLY)
    assert pex.derive_markers(repo, {}).noreply == OTHER_NOREPLY  # from git config when the words hold none
    assert pex.derive_markers(repo, {}, extra=["plumword", PUB_NOREPLY]).noreply == PUB_NOREPLY


@pytest.mark.parametrize("emails,extra,expected", [
    ([EMAIL], [], ""),  # no noreply address anywhere
    ([EMAIL, PUB_NOREPLY], [], PUB_NOREPLY),  # a past author's
    ([PUB_NOREPLY, OTHER_NOREPLY], [], ""),  # two different ones: cannot tell which
    ([PUB_NOREPLY, PUB_NOREPLY], [], PUB_NOREPLY),
    ([OTHER_NOREPLY], [PUB_NOREPLY], PUB_NOREPLY),  # the private words win
    ([], ["plumword"], ""),
    ([" " + PUB_NOREPLY + " "], [], PUB_NOREPLY),
])
def test_the_expected_address_is_exactly_one_noreply_address(emails, extra, expected):
    assert pex.expected_noreply(emails, extra) == expected


# --- fix round 3 review: the phrase blanking stays with the name rules; tags and replace refs ---------------------------
@pytest.mark.parametrize("over,rule", [({"user": "turns"}, "windows-user"), ({"extra": ["turns"]}, "marker")])
def test_the_phrase_is_blanked_for_the_name_rules_only(repo, out, over, rule):
    commit(repo, {"core/a.py": f"label = '{SHORT} turns'\n"})
    assert pex.export(repo, "HEAD", out, markers(name=SHORT_NAME, **over)).scan.counts == {rule: 1}


def test_an_annotated_tags_tagger_address_is_checked(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"}, PUB_NOREPLY)
    git(folder, "-c", f"user.email={PUB_NOREPLY}", "tag", "-a", "v1", "-m", "first")
    git(folder, "tag", "light")  # a lightweight tag has no tagger
    assert pex.scan_only(Path("."), folder, markers()).code == pex.EXIT_OK
    git(folder, "tag", "-a", "v2", "-m", "second")  # the helper's own t@example.invalid
    outcome = pex.scan_only(Path("."), folder, markers())
    assert outcome.scan.counts == {"commit-identity": 1}
    assert outcome.scan.files == {"commit-identity": [pex.HISTORY + "a tag's tagger address"]}


def test_a_tag_message_is_scanned(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"}, PUB_NOREPLY)
    git(folder, "-c", f"user.email={PUB_NOREPLY}", "tag", "-a", "v1", "-m", f"release for {EXTRA}")
    assert pex.scan_only(Path("."), folder, markers()).scan.files == {"marker": [pex.HISTORY + "a tag message"]}


def test_a_replace_ref_does_not_hide_a_commit(tmp_path):
    folder = public_repo(tmp_path)
    commit(folder, {"core/a.py": "X = 1\n"})  # the wrong address
    good = commit(folder, {"core/a.py": "X = 2\n"}, PUB_NOREPLY)
    git(folder, "replace", "-f", git(folder, "rev-parse", "HEAD~1"), good)  # log and rev-list would show the good one
    assert pex.scan_only(Path("."), folder, markers()).scan.counts == {"commit-identity": 1}
