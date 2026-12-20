"""Kill tests (plan section 8): a real process running a task is killed with `os._exit` at a
chosen moment, then `ghost resume` runs in a new process. Whatever the moment, no action may be
repeated and none may run without a question asked in the process that ran it. The sweep over
every saved step is in test_agent_kill_sweep.py, so the two can run at the same time."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from kill_case import NAMES, Case, scenario


def looks_then_a_move_that_is_killed(root):
    """After the live case of 2026-12-20: look, look, change (killed), look, change."""
    look = {"calls": [["fs__list_dir", {"path": str(root)}]]}
    move = lambda n: {  # noqa: E731
        "calls": [["fs__move", {"src": str(root / f"{n}.txt"), "dst": str(root / f"{n}2.txt")}]]
    }
    # two looks, so that only the cut-off move (not the move after it) keeps the third look legal
    return [look, look, move("a"), look, move("b"), {"finish": "done"}]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """Every scenario, run at the same time (a process takes about ten seconds to start here)."""
    base = tmp_path_factory.mktemp("kill")
    names = {
        "ask": "ask:2",  # the second question was answered "yes", then death
        "before": "move_before:2",
        "after": "move_after:2",
        "commit": "commit:2",
        "model": "model:3",
    }
    baseline = Case(base / "baseline")
    code, out, _ = baseline.child()
    assert code == 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {k: pool.submit(scenario, base / k, v) for k, v in names.items()}
        jobs["deny"] = pool.submit(scenario, base / "deny", "ask:2", True)
        jobs["reads"] = pool.submit(
            scenario, base / "reads", "move_before:1", steps=looks_then_a_move_that_is_killed
        )
        done = {k: j.result() for k, j in jobs.items()}
    return baseline, out, done


def test_an_uninterrupted_run_asks_once_per_move_and_leaves_no_saved_task(world):
    case, out = world[0], world[1]
    assert out["status"] == "done" and out["puts"] > 8
    assert case.moved() == NAMES and case.task_ids() == []
    case.check_invariants()
    assert [e[0] for e in case.events()].count("PROMPT") == 3


def test_killed_after_the_yes_and_before_the_action_the_move_is_asked_again(world):
    case, code, out, _ = world[2]["ask"]
    assert code == 0 and out["status"] == "done"
    prompts = [e for e in case.events() if e[0] == "PROMPT" and "b.txt" in e[2]]
    assert len({e[1] for e in prompts}) == 2  # asked in the first process and again in the second
    assert case.moved() == NAMES
    case.check_invariants()


def test_the_new_process_that_says_no_leaves_the_file_alone(world):
    case, code, out, _ = world[2]["deny"]
    assert code == 0
    assert not (case.root / "b2.txt").exists() and (case.root / "b.txt").exists()
    case.check_invariants()


def test_killed_in_the_middle_of_a_move_before_it_happened_it_is_not_repeated(world):
    case, code, out, _ = world[2]["before"]
    assert code == 0 and (case.root / "b.txt").exists() and not (case.root / "b2.txt").exists()
    assert out["actions"][1][2] == "interrupted"
    case.check_invariants()


def test_killed_in_the_middle_of_a_move_after_it_happened_it_is_not_repeated(world):
    case, code, out, _ = world[2]["after"]
    assert code == 0 and out["actions"][1][2] == "interrupted"
    assert case.moved() == NAMES  # the later move still ran, with its own question
    case.check_invariants()


def test_killed_after_the_audit_row_was_finished_the_result_is_the_recorded_one(world):
    case, code, out, _ = world[2]["commit"]
    assert code == 0 and out["actions"][1][2] == "ok" and case.moved() == NAMES
    case.check_invariants()


def test_killed_while_waiting_for_the_model_the_request_is_sent_again(world):
    case, code, out, _ = world[2]["model"]
    assert code == 0 and out["status"] == "done" and case.moved() == NAMES
    case.check_invariants()


def test_looking_again_after_a_cut_off_change_is_no_repeat_so_the_task_ends_as_done(world):
    """Look, look, move (killed inside it), resume, look: the third look is legal because the
    cut-off move may have changed something (D24, 2026-12-20)."""
    case, code, out, _ = world[2]["reads"]
    assert code == 0 and out["status"] == "done", out
    assert [a[2] for a in out["actions"]] == ["ok", "ok", "interrupted", "ok", "ok"]
    assert (case.root / "b2.txt").exists() and not (case.root / "a2.txt").exists()
    case.check_invariants()
