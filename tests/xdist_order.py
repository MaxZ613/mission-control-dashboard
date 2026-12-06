"""Stage 5.2 TS: under pytest-xdist's load scheduler, every worker starts with an even share of the slow tests.

tests/conftest.py imports the two hooks below (a child pytest in tests/test_ts_parallel.py imports them too)."""

from __future__ import annotations

import pytest

# --- TS: under pytest-xdist, the slow tests are shared out evenly from the start ------------------------------------------
# xdist's default scheduler (--dist load, xdist 3.8 scheduler/load.py) first gives each worker one run of CONSECUTIVE tests
# (chunk = max(min(N // workers // 4, --maxschedchunk), 2); round-robin one by one only when N < 2 x workers), then refills
# whichever worker runs low with a large block from the front of what is left. In file order the slow tests below sat
# together, so one or two workers got most of them and alone set the run's end. Here every worker's first chunk gets its
# share, dealt longest first to the least loaded worker by a rough cost (seconds under -n 8): the C9 dry run's six
# loop-flow cases, then the files whose tests drive a whole loop through the C5b harness (real git and eval children).
# Only under --dist load in an xdist worker (a plain run keeps file order); the order is a pure function of the collected
# items and the worker count, so every worker makes the same one (xdist refuses differing collections).
SLOW_TESTS = (("tests/test_c9_dryrun.py::test_the_loop_flow_end_to_end_with_fakes[tests-", 550.0),
              ("tests/test_c9_dryrun.py::test_the_loop_flow_end_to_end_with_fakes[pipeline-", 120.0),
              ("tests/test_c9_dryrun.py::test_the_loop_flow_end_to_end_with_fakes[calendar-", 110.0),
              *((f"tests/{name}.py::", 40.0) for name in (
                  "test_lineage_d1", "test_loop_c9_fixround", "test_loop_start_from_s5", "test_loop_wiring_c5b",
                  "test_loop_routes_c5b", "test_loop_tried_c9", "test_loop_card_patch_c9")))


def slow_cost(nodeid: str) -> float:
    """The test's rough cost from SLOW_TESTS (its first matching prefix), or 0.0 for every other test."""
    nodeid = nodeid.replace("\\", "/")
    return next((cost for prefix, cost in SLOW_TESTS if nodeid.startswith(prefix)), 0.0)


def first_chunk(total: int, workers: int, maxschedchunk: int | None) -> int:
    """The size of each worker's first run of tests under xdist's LoadScheduling (0: it deals them one by one)."""
    if total < 2 * workers:
        return 0
    return max(min(total // workers // 4, total if maxschedchunk is None else maxschedchunk), 2)


def deal_slow_tests(items: list, workers: int, chunk: int) -> list:
    """`items` reordered so that the i-th `chunk` of the result (worker i's first tests) starts with its share of the slow
    tests: each slow test, longest first (file order among equals), goes to the worker with the least cost so far that
    has room. Every other test keeps its file order, filling the chunks and then following them."""
    slow = sorted((item for item in items if slow_cost(item.nodeid) > 0), key=lambda item: -slow_cost(item.nodeid))
    if workers < 2 or not slow:
        return list(items)
    if chunk <= 0:  # one by one, in turn: longest first is already even
        return slow + [item for item in items if slow_cost(item.nodeid) == 0]
    shares: list[list] = [[] for _ in range(workers)]
    load = [0.0] * workers
    left_over = []
    for item in slow:
        room = [w for w in range(workers) if len(shares[w]) < chunk]
        if not room:
            left_over.append(item)
            continue
        w = min(room, key=lambda k: (load[k], k))
        shares[w].append(item)
        load[w] += slow_cost(item.nodeid)
    rest = iter([item for item in items if slow_cost(item.nodeid) == 0])
    order = []
    for share in shares:
        order += share
        order += [item for _, item in zip(range(chunk - len(share)), rest)]
    return order + left_over + list(rest)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """xdist (controller side): tell each worker the scheduler and its chunk cap. A worker's own config says dist "no"
    (xdist's remote.setup_config resets it), so it cannot read them itself."""
    node.workerinput["mc_dist"] = node.config.getoption("dist", None)
    node.workerinput["mc_maxschedchunk"] = node.config.getoption("maxschedchunk", None)


@pytest.hookimpl(trylast=True)  # after any deselection (-k, -m): the chunk size counts what really runs
def pytest_collection_modifyitems(config, items):
    worker = getattr(config, "workerinput", None)
    if worker is None or worker.get("mc_dist") != "load":
        return  # a plain run, the controller, or another xdist scheduler: file order
    workers = int(worker.get("workercount", 1))
    items[:] = deal_slow_tests(items, workers, first_chunk(len(items), workers, worker.get("mc_maxschedchunk")))
