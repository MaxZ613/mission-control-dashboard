#!/usr/bin/env python
"""Start a new loop repo from the template (stage 5.1 C4, plan §5).

    .venv\\Scripts\\python tools\\new_loop.py <empty folder>

Copies `loop-template/` into the folder (created if missing; refused if it holds anything, or if it is inside the
dashboard repo), runs `git init` and makes the first commit. Prints the commit; the loop's `"baseline": "initial"`
means this commit. Register the folder as a launch repo afterwards (with Windows Hello) and pin its grader at guided
setup. Exit codes: 0 done, 2 refused or failed (the folder is left empty again).
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from core.agents import loops  # noqa: E402
from core.agents.launcher import GitRunner  # noqa: E402

TEMPLATE = REPO / "loop-template"
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")
FALLBACK_NAME = "Mission Control"
FALLBACK_EMAIL = "mission-control@localhost"
MESSAGE = "loop: start from the Mission Control loop template"


class Refused(Exception):
    pass


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def check_target(target: Path) -> Path:
    target = Path(os.path.abspath(target))
    if _inside(Path(os.path.normcase(target)), Path(os.path.normcase(REPO.resolve()))):
        raise Refused("The folder is inside the dashboard repo; pick a folder outside it.")
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_dir():
            raise Refused("That path is not a folder.")
        if any(target.iterdir()):
            raise Refused("The folder is not empty.")
    elif not target.parent.is_dir():
        raise Refused("The folder's parent does not exist.")
    return target


def _clear(target: Path, created: bool) -> None:
    for child in list(target.iterdir()) if target.is_dir() else []:
        if child.is_dir() and not child.is_symlink():
            loops.remove_tree(child)
        else:
            child.unlink()
    if created:
        try:
            target.rmdir()
        except OSError:
            pass


def new_loop(target: Path, *, git=None, template: Path = TEMPLATE) -> str:
    """Copies the template, `git init`, first commit; returns the commit id. Raises Refused (the folder is emptied)."""
    git = git or GitRunner()
    target = check_target(target)
    loops.parse_loop_spec((template / "loop.json").read_bytes())  # never start a loop from a broken template
    created = not target.exists()
    target.mkdir(exist_ok=True)
    try:
        shutil.copytree(template, target, ignore=IGNORE, dirs_exist_ok=True)
        if git(target, ["init", "-q", "-b", "main"]).code != 0:
            raise Refused("git init failed.")
        who = []
        for key, fallback in (("user.name", FALLBACK_NAME), ("user.email", FALLBACK_EMAIL)):
            if not git(target, ["config", "--get", key]).out.strip():
                who += ["-c", f"{key}={fallback}"]
        if git(target, ["add", "-A"]).code != 0:
            raise Refused("git add failed.")
        if git(target, [*who, "commit", "-q", "-m", MESSAGE]).code != 0:
            raise Refused("git commit failed.")
        done = git(target, ["rev-parse", "HEAD"])
        commit = done.out.decode("ascii", "replace").strip()
        if done.code != 0 or not loops.COMMIT_RX.fullmatch(commit):
            raise Refused("git did not report the first commit.")
        return commit
    except BaseException:
        _clear(target, created)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Start a new loop repo from loop-template/ in an empty folder.")
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        commit = new_loop(args.folder)
    except (Refused, loops.LoopError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"loop repo ready: first commit {commit}")
    print("next: add the folder as a launch repo (Windows Hello), then pin its grader at guided setup")
    return 0


if __name__ == "__main__":
    sys.exit(main())
