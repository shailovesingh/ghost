"""Kill tests with a slow disk (every save takes 0.5 s) and with an older tasks.db.

The audit log is written before an action and the saved state may be older than it: after a crash
the audit log must win. An action that had begun is never prepared again as if nothing had
happened, whatever the state says (D34). See kill_case.py for the helpers."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from kill_case import NAMES, older_copy, scenario

SLOW = 0.5


def refill(case):
    """A new a.txt, so that a repeated move of a could succeed (as a click would)."""
    (case.root / "a.txt").write_text("a again")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    base = tmp_path_factory.mktemp("slow")
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {
            "before": pool.submit(scenario, base / "before", "move_before:1", slow_save=SLOW),
            "after": pool.submit(
                scenario, base / "after", "move_after:1", slow_save=SLOW, between=refill
            ),
            "ask": pool.submit(scenario, base / "ask", "ask:1", slow_save=SLOW),
        }
        for k in OLDER:
            jobs[f"old{k}"] = pool.submit(older_copy, base / f"old{k}", k)
        return {k: j.exception() or j.result() for k, j in jobs.items()}


def outcome(world, key):
    got = world[key]
    if isinstance(got, BaseException):  # this scenario did not even get to its end
        raise got
    return got


# Not 1: a process killed at its very first save has usually stored nothing to resume.
OLDER = (2, 3, 4, 5)


def test_slow_saves_killed_before_the_move_it_is_not_prepared_again(world):
    case, code, out, _ = outcome(world, "before")
    assert code == 0 and out["actions"][0][2] == "interrupted"
    assert (case.root / "a.txt").exists() and not (case.root / "a2.txt").exists()
    assert case.moved() == ["b", "c"]
    case.check_invariants()


def test_slow_saves_killed_after_the_move_it_is_not_repeated(world):
    case, code, out, _ = outcome(world, "after")
    assert code == 0 and out["actions"][0][2] == "interrupted"
    assert [e[2] for e in case.events() if e[0] == "MOVE"].count(str(case.root / "a.txt")) == 1
    assert (case.root / "a2.txt").exists() and (case.root / "a.txt").read_text() == "a again"
    assert case.moved() == NAMES
    case.check_invariants(refilled=["a"])


def test_slow_saves_killed_after_the_answer_the_move_is_asked_again_and_runs_once(world):
    case, code, out, _ = outcome(world, "ask")
    assert code == 0 and out["status"] == "done" and case.moved() == NAMES
    case.check_invariants()


@pytest.mark.parametrize("k", OLDER)
def test_an_older_tasks_db_does_not_make_ghost_repeat_a_move(world, k):
    """The copy was saved `k` steps into the task; the move began after it."""
    case, code, out, _ = outcome(world, f"old{k}")
    assert code == 0 and out["actions"][0][2] == "interrupted"
    assert [e[2] for e in case.events() if e[0] == "MOVE"].count(str(case.root / "a.txt")) == 1
    assert case.moved() == NAMES
    case.check_invariants()
