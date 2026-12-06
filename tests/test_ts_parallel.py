"""Stage 5.2 TS: the suite's own rules for parallel runs (pytest-xdist): under xdist's load scheduler each worker starts
with an even share of the slow tests, and the loop harness's toy repos are copies of ones built once per session."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import xdist_order
import loop_wiring_harness as lwh
from test_agents_b7 import git


def items(*nodeids):
    return [SimpleNamespace(nodeid=n) for n in nodeids]


FLOW = "tests/test_c9_dryrun.py::test_the_loop_flow_end_to_end_with_fakes"


def test_the_slow_tests_have_costs_longest_first_and_every_other_test_none():
    cost = xdist_order.slow_cost
    assert cost(f"{FLOW}[tests-2]") > cost(f"{FLOW}[pipeline-1]") > cost(f"{FLOW}[calendar-2]") > \
        cost("tests/test_lineage_d1.py::test_any") == cost("tests/test_loop_wiring_c5b.py::t") > 0
    assert cost(f"tests\\test_c9_dryrun.py::test_the_loop_flow_end_to_end_with_fakes[tests-1]") == cost(f"{FLOW}[tests-1]")
    assert cost("tests/test_c9_dryrun.py::test_a_start_version_inside_the_headroom_band") == 0
    assert cost("tests/test_x.py::test_tests-1") == 0 and cost("tests/test_lineage_d1_other.py::t") == 0


class Config:
    """What pytest_collection_modifyitems reads of a config (an xdist worker when `workerinput` is given)."""

    def __init__(self, workers=None, dist="load", maxschedchunk=None):
        if workers is not None:
            self.workerinput = {"workerid": "gw0", "workercount": workers, "mc_dist": dist,
                                "mc_maxschedchunk": maxschedchunk}
        self.options = {"dist": dist, "maxschedchunk": maxschedchunk, "numprocesses": workers,
                        "tx": [f"{workers}*popen"] if workers else []}

    def getoption(self, name, default=None):
        return self.options.get(name, default)

    getvalue = getoption


def suite(fast=600, lh=40):
    """A file-ordered collection like the real one: fast tests around the flow cases and the LH-heavy files."""
    ids = [f"tests/test_a.py::t{i}" for i in range(fast // 2)]
    ids += [f"{FLOW}[{which}-{r}]" for r in (1, 2) for which in ("pipeline", "calendar", "tests")]
    ids += [f"tests/test_lineage_d1.py::t{i}" for i in range(lh // 2)]
    ids += [f"tests/test_loop_wiring_c5b.py::t{i}" for i in range(lh // 2)]
    ids += [f"tests/test_z.py::t{i}" for i in range(fast // 2)]
    return items(*ids)


def first_chunks_under_xdist(order, workers):
    """Each worker's first tests as xdist's real LoadScheduling hands them out (fake nodes, nothing is run)."""
    from xdist.scheduler.load import LoadScheduling

    class Node:
        shutting_down = False

        def __init__(self, n):
            self.sent = []
            self.gateway = SimpleNamespace(id=f"gw{n}")

        def send_runtest_some(self, indexes):
            self.sent.extend(indexes)

        def shutdown(self):
            self.shutting_down = True

    sched = LoadScheduling(Config(workers))
    nodes = [Node(n) for n in range(workers)]
    collection = [i.nodeid for i in order]
    for node in nodes:
        sched.add_node(node)
        sched.add_node_collection(node, collection)
    sched.schedule()
    return [[collection[i] for i in node.sent] for node in nodes]


def test_under_xdist_each_worker_starts_with_an_even_share_of_the_slow_tests():
    for workers in (2, 4, 8):
        order = suite()
        xdist_order.pytest_collection_modifyitems(Config(workers), order)
        chunks = first_chunks_under_xdist(order, workers)
        flows = [sum(x.startswith(FLOW) for x in c) for c in chunks]
        assert sum(flows) == 6 and max(flows) <= -(-6 // workers), (workers, flows)
        costs = [sum(xdist_order.slow_cost(x) for x in c) for c in chunks]
        assert max(costs) - min(costs) <= 550, (workers, costs)  # within one tests-loop case of each other
        tests_cases = [sum(x.startswith(f"{FLOW}[tests-") for x in c) for c in chunks]
        assert max(tests_cases) == 1  # the two longest never share a worker
    # nothing lost or doubled; the fast tests keep file order; a slow file's tests are dealt out, each worker's share in
    # file order
    order = suite()
    xdist_order.pytest_collection_modifyitems(Config(8), order)
    assert sorted(i.nodeid for i in order) == sorted(i.nodeid for i in suite())
    fast = [i.nodeid for i in order if xdist_order.slow_cost(i.nodeid) == 0]
    assert fast == [i.nodeid for i in suite() if xdist_order.slow_cost(i.nodeid) == 0]
    place = {i.nodeid: n for n, i in enumerate(suite())}
    for chunk in first_chunks_under_xdist(order, 8):
        lineage = [place[x] for x in chunk if x.startswith("tests/test_lineage_d1.py")]
        assert lineage == sorted(lineage)


def test_the_controller_tells_each_worker_its_scheduler_and_chunk_cap():
    node = SimpleNamespace(workerinput={"workerid": "gw3"}, config=Config(None, dist="load", maxschedchunk=7))
    xdist_order.pytest_configure_node(node)
    assert node.workerinput == {"workerid": "gw3", "mc_dist": "load", "mc_maxschedchunk": 7}


@pytest.mark.timeout(240)  # a whole child pytest with 2 workers: under -n 8 it can pass the default 30 s
def test_in_a_real_xdist_run_each_worker_starts_with_the_slow_file(tmp_path):
    """End to end: a child pytest -n 2 with this suite's ordering hooks (tests/xdist_order.py), collecting 8 fast tests and 4 of an LH-heavy file
    name; each worker's first test is from that file (in file order it would be the fast ones)."""
    import sys

    import children
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    project = tmp_path / "proj"
    (project / "tests").mkdir(parents=True)
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "tests" / "conftest.py").write_text(
        "from xdist_order import pytest_collection_modifyitems, pytest_configure_node  # noqa: F401\n", encoding="utf-8")
    (project / "tests" / "test_a.py").write_text("".join(f"def test_fast{i}():\n    pass\n" for i in range(8)),
                                                 encoding="utf-8")
    (project / "tests" / "test_loop_card_patch_c9.py").write_text(
        "".join(f"def test_slow{i}():\n    pass\n" for i in range(4)), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env["PYTHONPATH"] = str(root / "tests")  # xdist_order from this checkout
    done = children.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", "2", "-v", "tests"],
                        cwd=project, env=env, capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stdout[-600:]
    first = {}
    for line in done.stdout.splitlines():
        if line.startswith("[gw") and "PASSED" in line:
            first.setdefault(line[:5], line.split("PASSED ")[1].strip())
    assert sorted(first) == ["[gw0]", "[gw1]"], done.stdout[-600:]
    assert all("test_loop_card_patch_c9.py::test_slow" in test for test in first.values()), first


def test_the_order_is_the_same_in_every_worker():
    a, b = suite(), suite()
    xdist_order.pytest_collection_modifyitems(Config(8), a)
    xdist_order.pytest_collection_modifyitems(Config(8), b)
    assert [i.nodeid for i in a] == [i.nodeid for i in b]


def test_the_chunk_is_xdists_and_honours_maxschedchunk():
    assert xdist_order.first_chunk(8000, 8, None) == 250
    assert xdist_order.first_chunk(8000, 8, 10) == 10
    assert xdist_order.first_chunk(20, 8, None) == 2  # never below 2
    assert xdist_order.first_chunk(15, 8, None) == 0  # fewer than 2 per worker: dealt one by one


def test_few_tests_are_dealt_one_by_one_longest_first():
    order = items("tests/a.py::one", f"{FLOW}[calendar-1]", f"{FLOW}[tests-1]")
    xdist_order.pytest_collection_modifyitems(Config(4), order)
    assert [i.nodeid for i in order] == [f"{FLOW}[tests-1]", f"{FLOW}[calendar-1]", "tests/a.py::one"]


def test_a_plain_run_another_scheduler_and_the_controller_keep_file_order():
    for config in (Config(None), Config(8, dist="worksteal"), Config(8, dist="loadfile")):
        order = suite()
        xdist_order.pytest_collection_modifyitems(config, order)
        assert [i.nodeid for i in order] == [i.nodeid for i in suite()]


def test_a_templated_repo_is_its_own_copy_with_the_same_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(lwh, "TEMPLATE_ROOT", tmp_path / "templates")
    (tmp_path / "templates").mkdir()
    builds = []

    def build(target, env):
        builds.append(target)
        lwh.toy_repo(target, {"a.txt": "one"}, env)

    lwh.from_template(tmp_path / "first", "k", build)
    lwh.from_template(tmp_path / "second", "k", build)
    assert builds == [tmp_path / "templates" / "k.partial"]  # built once, then copied
    head = git(tmp_path / "first", "rev-parse", "HEAD")
    assert git(tmp_path / "second", "rev-parse", "HEAD") == head
    assert git(tmp_path / "second", "status", "--porcelain") == ""  # a clean work tree after the copy
    assert git(tmp_path / "second", "log", "-1", "--format=%an") == "t"  # the identity make_repo uses
    lwh.commit(tmp_path / "first", {"b.txt": "two"})  # what one test does to its copy stays its own
    assert git(tmp_path / "second", "rev-parse", "HEAD") == head
    assert not (tmp_path / "second" / "b.txt").exists()


def test_a_template_is_built_in_a_neutral_git_environment_and_this_process_keeps_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(lwh, "TEMPLATE_ROOT", tmp_path / "templates")
    (tmp_path / "templates").mkdir()
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))  # would send every git call to another repo
    before = dict(os.environ)
    seen = []
    lwh.from_template(tmp_path / "r", "k", lambda target, env: (seen.append(env), lwh.toy_repo(target, {"a": "1"}, env)))
    env = seen[0]
    assert "GIT_DIR" not in env and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert Path(env["HOME"]) == tmp_path / "templates" / "home"
    assert Path(env["GIT_CONFIG_GLOBAL"]).read_bytes() == b""
    assert dict(os.environ) == before  # never changed in this process
    assert (tmp_path / "r" / "a").is_file()


def test_a_build_that_fails_is_never_copied_and_the_next_one_starts_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(lwh, "TEMPLATE_ROOT", tmp_path / "templates")
    (tmp_path / "templates").mkdir()

    def broken(target, env):
        target.mkdir()
        (target / "half").write_text("x", encoding="utf-8")
        raise subprocess.SubprocessError("git failed")

    try:
        lwh.from_template(tmp_path / "first", "k", broken)
    except subprocess.SubprocessError:
        pass
    assert not (tmp_path / "templates" / "k").exists() and not (tmp_path / "first").exists()
    lwh.from_template(tmp_path / "second", "k", lambda target, env: lwh.toy_repo(target, {"a.txt": "one"}, env))
    assert not (tmp_path / "second" / "half").exists() and (tmp_path / "second" / "a.txt").is_file()


def test_without_a_template_root_each_repo_is_built_in_place(tmp_path, monkeypatch):
    monkeypatch.setattr(lwh, "TEMPLATE_ROOT", None)
    monkeypatch.delitem(sys.modules, "tests.loop_wiring_harness", raising=False)
    built = []
    lwh.from_template(tmp_path / "r", "k", lambda target, env: built.append((target, env)))
    assert built == [(tmp_path / "r", None)]


def test_the_harness_imported_under_its_other_name_uses_the_sessions_templates(tmp_path, monkeypatch):
    """test_restart_c2b imports it lazily as tests.loop_wiring_harness (a second module object), after conftest's
    session fixture ran: it finds the template root set on loop_wiring_harness."""
    import tests.loop_wiring_harness as other

    assert other is not lwh and lwh.TEMPLATE_ROOT is not None  # the session fixture's root (this run's basetemp)
    monkeypatch.setattr(other, "TEMPLATE_ROOT", None)
    assert other.template_root() == lwh.TEMPLATE_ROOT
    built = []
    other.from_template(tmp_path / "r", "lazy-" + tmp_path.name, lambda target, env: (
        built.append(target), other.toy_repo(target, {"a": "1"}, env)))
    assert built == [lwh.TEMPLATE_ROOT / f"lazy-{tmp_path.name}.partial"] and (tmp_path / "r" / "a").is_file()


def test_different_files_get_different_templates():
    assert lwh._key_of({"a": "1"}) != lwh._key_of({"a": "2"}) != lwh._key_of({"b": "1"})
    assert lwh._key_of({"a": "1", "b": b"2"}) == lwh._key_of({"b": "2", "a": "1"})
