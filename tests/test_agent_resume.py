"""Saving and resuming a task (Phase 4, plan section 5), in one process. The kill tests, which
stop real processes, are in `test_agent_kill.py`."""

import contextlib
import io
import json
from pathlib import Path

import pytest
from conftest import FakeApprover, make_env
from fake_llm import FakeLLM, api_error, call, finish, reply

from ghost.agent.graph import (
    CannotResume,
    TaskBusy,
    forget_tasks,
    resume_task,
    run_task,
)
from ghost.agent.messages import agent_tool_names
from ghost.agent.record import format_report
from ghost.agent.store import TaskStore
from ghost.executor import CancelToken, Executor

URL, MODEL = "https://api.example/v1", "m-1"


@pytest.fixture
def renv(tmp_path):
    env = make_env(tmp_path, desktop_apps=())
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    env.store = TaskStore(env.data)
    return env


def go(env, llm, **kw):
    kw.setdefault("llm_url", URL)
    kw.setdefault("llm_model", MODEL)
    out = kw.pop("out", io.StringIO())
    return run_task("do the thing", llm, env.executor, env.registry, out=out, store=env.store, **kw)


def second_process(env, approver=None):
    """A fresh executor on the same settings and audit log: what a new `ghost resume` builds."""
    ex = Executor(
        env.registry,
        env.settings,
        env.audit,
        approver or FakeApprover(),
        cancel=CancelToken(),
        agent_tools=agent_tool_names(env.registry, env.settings),
    )
    return ex


def resume(env, ex, llm, task_id, **kw):
    kw.setdefault("llm_url", URL)
    kw.setdefault("llm_model", MODEL)
    out = kw.pop("out", io.StringIO())
    return resume_task(task_id, llm, ex, env.registry, env.store, out=out, **kw)


def stopped_after_one_move(env):
    """Run a task that is stopped (Stop pressed) after its first call; returns the result."""
    (env.root / "a.txt").write_text("secret words in a")
    first = call("fs__move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    llm = FakeLLM(
        reply(first),
        reply(call("sys__info", {})),
        on_chat=lambda n: env.cancel.cancel() if n == 2 else None,
    )
    return go(env, llm)


def test_a_task_that_was_stopped_is_saved_and_can_be_resumed(renv):
    r = stopped_after_one_move(renv)
    assert r.status == "cancelled" and r.resumable and r.task_id
    assert renv.store.get(r.task_id).state == "resumable"
    assert f"ghost resume {r.task_id}" in format_report(r)

    ex = second_process(renv)
    llm = FakeLLM(reply(finish("done", "moved it", [1])))
    out = io.StringIO()
    r2 = resume(renv, ex, llm, r.task_id, out=out)
    assert r2.status == "done" and r2.evidence == [1] and not r2.resumable
    assert (renv.root / "b.txt").exists()
    # it shows the task and Ghost's record so far, then continues
    assert "Resuming task" in out.getvalue() and "fs.move" in out.getvalue()
    # the conversation was restored: the model saw the earlier move and its result
    seen = llm.seen[0]
    assert any("fs__move" in json.dumps(m) for m in seen if m["role"] == "assistant")
    assert seen[0]["role"] == "system" and "interrupted and is now continued" in seen[0]["content"]
    # a finished task is deleted
    assert renv.store.get(r.task_id) is None


def test_counters_continue_after_a_resume_so_a_resume_is_no_way_round_the_limits(renv):
    from ghost.agent.record import Limits

    llm = FakeLLM(
        reply(call("fs__list_dir", {"path": str(renv.root)})),
        reply(call("fs__list_dir", {"path": str(renv.root), "limit": 3})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    assert r.resumable and r.model_calls == 2 and r.tokens == 200
    ex = second_process(renv)
    llm2 = FakeLLM(reply(call("sys__info", {})), reply(call("sys__info", {"x": 1})))
    r2 = resume(renv, ex, llm2, r.task_id, limits=Limits(model_calls=3))
    # 2 calls before the stop + 1 after: the limit of 3 is reached, not 3 more calls
    assert r2.status == "unfinished" and "3 model calls" in r2.reason and r2.model_calls == 3
    assert not r2.resumable and renv.store.get(r.task_id) is None


def test_user_denials_and_repeat_memory_come_back_after_a_resume(renv):
    renv.approver.approve = False
    (renv.root / "t.txt").write_text("x")
    read = lambda n: call("fs__read_text", {"path": str(renv.root / "t.txt"), "max_bytes": n})  # noqa: E731
    llm = FakeLLM(
        reply(read(10)),
        reply(read(11)),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 3 else None,
    )
    r = go(renv, llm)
    assert r.resumable
    ex = second_process(renv, FakeApprover(approve=False))
    r2 = resume(renv, ex, FakeLLM(reply(read(12))), r.task_id)
    assert r2.status == "stopped" and "denied 3 actions" in r2.reason  # 2 before + 1 after
    assert not r2.resumable


def test_the_private_read_mark_survives_a_resume_so_the_web_stays_closed(renv):
    (renv.root / "t.txt").write_text("private words")
    llm = FakeLLM(
        reply(call("fs__read_text", {"path": str(renv.root / "t.txt")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    assert r.resumable and renv.executor.web.private_read is False  # ended: cleared
    ex = second_process(renv)
    seen = {}

    def peek(n):
        seen["flag"] = ex.web.private_read

    resume(renv, ex, FakeLLM(reply(finish("failed", "x")), on_chat=peek), r.task_id)
    assert seen["flag"] is True


def test_the_private_read_mark_is_also_rebuilt_from_the_audit_log(renv):
    """The state can be edited; the read left audit rows (and a crash can hit between the read
    and the save)."""
    (renv.root / "t.txt").write_text("private words")
    llm = FakeLLM(
        reply(call("fs__read_text", {"path": str(renv.root / "t.txt")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    ex = second_process(renv)
    _edit_state(renv, r.task_id, private_read=False)  # forged: the mark removed
    seen = {}
    resume(
        renv,
        ex,
        FakeLLM(reply(finish("failed", "x")), on_chat=lambda n: seen.update(f=ex.web.private_read)),
        r.task_id,
    )
    assert seen["f"] is True


def test_a_limit_a_finish_and_three_denials_end_a_task_for_good(renv):
    r = go(renv, FakeLLM(reply(finish("done", "x"))))
    assert not r.resumable and renv.store.all() == []
    renv.approver.approve = False
    (renv.root / "t.txt").write_text("x")
    reads = [
        reply(call("fs__read_text", {"path": str(renv.root / "t.txt"), "max_bytes": n}))
        for n in (5, 6, 7)
    ]
    r = go(renv, FakeLLM(*reads))
    assert r.status == "stopped" and not r.resumable and renv.store.all() == []


@pytest.mark.parametrize("kind", ["rate_limit", "auth", "timeout", "connection", "server"])
def test_a_provider_problem_can_be_resumed(renv, kind):
    r = go(renv, FakeLLM(reply(call("sys__info", {})), api_error(kind, "boom")))
    assert r.status == "unfinished" and r.resumable
    r2 = resume(renv, second_process(renv), FakeLLM(reply(finish("done", "ok", [1]))), r.task_id)
    assert r2.status == "done"


def test_an_unanswered_prompt_can_be_resumed_and_asks_again(renv):
    class Away:
        def ask(self, request):
            from ghost.security.approval import ApprovalResult

            return ApprovalResult(False, request.ops_hash, "timed out", unattended=True)

    renv.executor.approver = Away()
    mk = call("fs__make_dir", {"path": str(renv.root / "d")})
    r = go(renv, FakeLLM(reply(mk)))
    assert r.status == "stopped" and r.resumable
    approver = FakeApprover()
    llm = FakeLLM(
        reply(call("fs__make_dir", {"path": str(renv.root / "d")})),
        reply(finish("done", "made", [3])),  # row 2 closed the stopped stretch
    )
    r2 = resume(renv, second_process(renv, approver), llm, r.task_id)
    assert r2.status == "done" and (renv.root / "d").is_dir()
    assert len(approver.requests) == 1  # asked again: the earlier "no answer" was not kept


def test_an_unexpected_error_ends_a_task_for_good(renv):
    class Boom(FakeLLM):
        def chat(self, messages, tools):
            raise ZeroDivisionError("x")

    r = go(renv, Boom())
    assert r.status == "unfinished" and not r.resumable and renv.store.all() == []


# --- refusals ---------------------------------------------------------------------------------


def test_another_provider_or_model_refuses_the_resume(renv):
    r = stopped_after_one_move(renv)
    for kw in ({"llm_model": "other"}, {"llm_url": "https://elsewhere.example/v1"}):
        with pytest.raises(CannotResume, match="what it read was approved for the first one"):
            resume(renv, second_process(renv), FakeLLM(), r.task_id, **kw)
    assert renv.store.get(r.task_id).state == "resumable"  # refusing changed nothing


@pytest.mark.parametrize("bad", ["", "zz", "../x", "0" * 8, "ABCDEF12", "a" * 9])
def test_unknown_or_malformed_ids_are_refused(renv, bad):
    with pytest.raises(CannotResume, match="no saved task"):
        resume(renv, second_process(renv), FakeLLM(), bad)


def test_a_task_that_is_running_in_another_process_is_refused(renv):
    r = stopped_after_one_move(renv)
    held = renv.store.lock(r.task_id)  # "another process" holds the task
    assert held is not None
    try:
        assert renv.store.is_running(r.task_id)
        with pytest.raises(TaskBusy):
            resume(renv, second_process(renv), FakeLLM(), r.task_id)
        assert forget_tasks(renv.store, [r.task_id]) == []  # and it is not deleted either
    finally:
        held.close()
    assert not renv.store.is_running(r.task_id)


def test_a_resumed_task_holds_the_lock_while_it_runs(renv):
    r = stopped_after_one_move(renv)
    ex = second_process(renv)
    inside = {}
    llm = FakeLLM(
        reply(finish("done", "x")),
        on_chat=lambda n: inside.update(running=renv.store.is_running(r.task_id)),
    )
    resume(renv, ex, llm, r.task_id)
    assert inside["running"] is True
    assert not renv.store.is_running(r.task_id)


def test_folders_removed_in_the_meantime_are_off_limits_after_a_resume(renv):
    (renv.root / "k.txt").write_text("x")
    llm = FakeLLM(
        reply(call("sys__info", {})), on_chat=lambda n: renv.cancel.cancel() if n == 1 else None
    )
    r = go(renv, llm)
    llm2 = FakeLLM(
        reply(call("fs__list_dir", {"path": str(renv.root)})), reply(finish("failed", "denied"))
    )
    # a fresh executor built from settings without the root
    from ghost.config import Settings

    settings = Settings(allowed_roots=[], data_dir=renv.data, browser=False)
    ex2 = Executor(
        renv.registry,
        settings,
        renv.audit,
        FakeApprover(),
        cancel=CancelToken(),
        agent_tools=agent_tool_names(renv.registry, settings),
    )
    r2 = resume(renv, ex2, llm2, r.task_id)
    assert r2.actions[-1].status == "denied" and "none" in llm2.seen[0][0]["content"]


# --- forgetting and the list ------------------------------------------------------------------


def test_forget_deletes_a_task_and_its_text_and_ignores_bad_ids(renv):
    r = stopped_after_one_move(renv)
    assert forget_tasks(renv.store, ["nonsense", "../../x", r.task_id]) == [r.task_id]
    assert renv.store.all() == []
    with pytest.raises(CannotResume):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)


def test_tasks_older_than_seven_days_are_expired(renv):
    from datetime import UTC, datetime, timedelta

    r = stopped_after_one_move(renv)
    assert renv.store.expired() == []
    later = datetime.now(UTC) + timedelta(days=7, minutes=1)
    assert renv.store.expired(later) == [r.task_id]


# --- retention (D35) --------------------------------------------------------------------------


def _bytes(env) -> bytes:
    """Every byte the store keeps on disk: the index and each task's folder (its database, the log
    and the box's temporary files)."""
    return b"".join(p.read_bytes() for p in sorted(env.store.dir.rglob("*")) if p.is_file())


def test_file_text_is_in_the_saved_task_and_gone_from_the_database_file_when_the_task_ends(renv):
    marker = "KEEP-THIS-OUT-OF-THE-DB-0451"
    (renv.root / "n.txt").write_text(marker)
    llm = FakeLLM(
        reply(call("fs__read_text", {"path": str(renv.root / "n.txt")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    assert r.resumable and marker.encode() in _bytes(renv)  # saved, as plain text (D35)
    r2 = resume(renv, second_process(renv), FakeLLM(reply(finish("failed", "done"))), r.task_id)
    assert not r2.resumable
    assert marker.encode() not in _bytes(renv)


def test_forget_also_removes_the_text_from_the_file(renv):
    marker = "FORGET-ME-1234567"
    (renv.root / "n.txt").write_text(marker)
    llm = FakeLLM(
        reply(call("fs__read_text", {"path": str(renv.root / "n.txt")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    assert marker.encode() in _bytes(renv)
    forget_tasks(renv.store, [r.task_id])
    assert marker.encode() not in _bytes(renv)


def _edit_state(env, task_id, **changes):
    """Rewrite the newest saved state the way someone with the file could."""
    import sqlite3

    from ghost.agent.graph import _SERDE

    conn = sqlite3.connect(env.store.db_path(task_id))
    try:
        cid, kind, blob = conn.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints WHERE thread_id = ? "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        checkpoint = _SERDE.loads_typed((kind, blob))
        checkpoint["channel_values"].update(changes)
        kind, blob = _SERDE.dumps_typed(checkpoint)
        conn.execute(
            "UPDATE checkpoints SET type = ?, checkpoint = ? WHERE thread_id = ? "
            "AND checkpoint_id = ?",
            (kind, blob, task_id, cid),
        )
        conn.commit()
    finally:
        conn.close()


def test_the_history_entry_of_a_resumed_task_is_built_from_the_hosts_records_not_the_state(renv):
    """A163: the saved state can be written by a box. The text comes from the host's list of
    tasks and the summary rule looks at the audit rows, so editing the state hides nothing."""
    from ghost.agent.ending import SUMMARY_NOT_KEPT

    (renv.root / "t.txt").write_text("private words")
    llm = FakeLLM(
        reply(call("fs__read_text", {"path": str(renv.root / "t.txt")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go(renv, llm)
    assert r.resumable
    lie = [a.model_copy(update={"tool": "sys.info"}).model_dump(mode="json") for a in r.actions]
    _edit_state(renv, r.task_id, task="FORGED TEXT", actions=lie)  # not a read, another text
    ex = second_process(renv)
    r2 = resume(renv, ex, FakeLLM(reply(finish("done", "private words are: abc"))), r.task_id)
    assert r2.status == "done"
    (entry,) = [e for e in ex.memory.history(50)[0] if e.task_id == r.task_id]
    assert entry.task == "do the thing" and "FORGED" not in entry.task
    assert entry.summary == SUMMARY_NOT_KEPT  # the read is in the audit rows


# --- forged and damaged state (plan sections 7 and 8) -----------------------------------------


class Crash(BaseException):
    """The process dies here: nothing after it runs, and nothing catches it but the test."""


def paused_at_the_prompt(env):
    """A task whose process died while the question was on the screen: the saved state says
    "paused at approve" and names a call held in the dead process's memory."""
    (env.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})

    def die(request):
        raise KeyboardInterrupt

    env.approver.ask = die
    r = go(env, FakeLLM(reply(move)))
    assert r.resumable and r.status == "cancelled"
    return r


def test_a_crash_between_the_approval_and_the_action_never_runs_the_action_unasked(renv):
    """The experiment of plan section 2: LangGraph had saved the "yes" and ran the action on
    resume. Now the answer lives only in the executor's memory."""
    (renv.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})
    real = renv.executor.commit

    def die(prepared):
        raise Crash

    renv.executor.commit = die  # the yes was given; the process dies before it acts
    with pytest.raises(Crash):
        go(renv, FakeLLM(reply(move)))
    renv.executor.commit = real
    assert (renv.root / "a.txt").exists() and len(renv.approver.requests) == 1
    (row,) = renv.store.all()
    assert row.state == "running"  # nobody ended it

    nobody = FakeApprover(approve=False)  # the owner is asked again, and says no
    ex = second_process(renv, nobody)
    r = resume(renv, ex, FakeLLM(reply(finish("failed", "denied"))), row.task_id)
    assert len(nobody.requests) == 1 and (renv.root / "a.txt").exists()
    assert not (renv.root / "b.txt").exists() and r.actions[0].status == "denied"


def test_a_saved_yes_and_a_forged_state_open_nothing(renv):
    r = paused_at_the_prompt(renv)
    _edit_state(renv, r.task_id, phase="act")  # forged: "approved, go ahead"
    nobody = FakeApprover(approve=False)
    r2 = resume(
        renv, second_process(renv, nobody), FakeLLM(reply(finish("failed", "no"))), r.task_id
    )
    assert len(nobody.requests) == 1  # asked
    assert (renv.root / "a.txt").exists() and not (renv.root / "b.txt").exists()
    assert r2.actions[0].status == "denied"


def test_forged_arguments_are_decided_again_by_the_policy(renv):
    r = paused_at_the_prompt(renv)
    outside = renv.outside / "stolen.txt"
    calls = [
        {
            "id": "call_1",
            "name": "fs__move",
            "arguments": json.dumps({"src": str(renv.root / "a.txt"), "dst": str(outside)}),
        }
    ]
    _edit_state(renv, r.task_id, calls=calls)
    approver = FakeApprover()
    r2 = resume(
        renv, second_process(renv, approver), FakeLLM(reply(finish("failed", "x"))), r.task_id
    )
    assert approver.requests == []  # denied by the policy before any question
    assert (renv.root / "a.txt").exists() and not outside.exists()
    assert r2.actions[0].status == "denied" and r2.actions[0].denied_by == "policy"


def test_a_forged_token_is_not_a_held_call(renv):
    r = paused_at_the_prompt(renv)
    _edit_state(renv, r.task_id, phase="act", token="0123456789abcdef")
    nobody = FakeApprover(approve=False)
    resume(renv, second_process(renv, nobody), FakeLLM(reply(finish("failed", "no"))), r.task_id)
    assert len(nobody.requests) == 1 and (renv.root / "a.txt").exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"phase": "bogus"},
        {"idx": 99},
        {"actions": [{"n": "one"}]},
        {"actions": [__import__("pathlib").Path("C:/x")]},
        {"model_calls": "many"},
        {"messages": "not a list"},
        {"seen": {"k": "x"}},
        {"results": [[0, "t", {"ok": "maybe"}]]},
    ],
)
def test_state_that_is_not_what_ghost_wrote_cannot_be_resumed_and_does_not_crash(renv, changes):
    r = stopped_after_one_move(renv)
    _edit_state(renv, r.task_id, **changes)
    with pytest.raises(CannotResume, match="damaged|not what Ghost wrote|could not be read"):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)
    assert (renv.root / "b.txt").exists()
    assert forget_tasks(renv.store, [r.task_id]) == [r.task_id]  # and it can be deleted


def test_cut_off_data_cannot_be_resumed(renv):
    import sqlite3

    r = stopped_after_one_move(renv)
    conn = sqlite3.connect(renv.store.db_path(r.task_id))
    conn.execute(
        "UPDATE checkpoints SET checkpoint = substr(checkpoint, 1, 40) WHERE thread_id = ?",
        (r.task_id,),
    )
    conn.commit()
    conn.close()
    with pytest.raises(CannotResume, match="could not be read|damaged"):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)


def test_a_pickle_in_the_database_is_never_loaded(renv, tmp_path):
    import pickle
    import sqlite3

    r = stopped_after_one_move(renv)
    marker = tmp_path / "pickled.txt"

    class Evil:
        def __reduce__(self):
            return (marker.write_text, ("ran",))

    conn = sqlite3.connect(renv.store.db_path(r.task_id))
    conn.execute(
        "UPDATE checkpoints SET type = 'pickle', checkpoint = ? WHERE thread_id = ?",
        (pickle.dumps(Evil()), r.task_id),
    )
    conn.commit()
    conn.close()
    with pytest.raises(CannotResume):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)
    assert not marker.exists()


def test_a_damaged_database_file_is_a_clean_refusal(renv):
    r = stopped_after_one_move(renv)
    path = renv.store.db_path(r.task_id)
    data = path.read_bytes()
    path.write_bytes(b"this is not a database" + data[22:200])
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    with pytest.raises(CannotResume, match="damaged|could not be read"):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)


def test_a_task_that_ended_for_good_cannot_be_resumed_even_if_the_row_says_so(renv):
    r = stopped_after_one_move(renv)
    _edit_state(renv, r.task_id, final={"status": "done", "resumable": False}, phase="end")
    with pytest.raises(CannotResume, match="has ended"):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)


# --- a call that was cut off while it ran (plan section 4) ------------------------------------


def move_then(env, after, *, crash_before=False):
    """Run the first call of a task whose process dies inside the move (before or after it)."""
    from ghost.tools import filesystem as fs_mod

    (env.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    real = fs_mod._do_move

    def dying(*a, **kw):
        if crash_before:
            raise Crash
        real(*a, **kw)
        raise Crash

    fs_mod._do_move = dying
    try:
        with pytest.raises(Crash):
            go(env, FakeLLM(reply(move)))
    finally:
        fs_mod._do_move = real
    (row,) = env.store.all()
    # a real kill cannot finish the audit row; the executor's Ctrl+C handling did, so undo that
    for r in env.rows():
        env.audit.update(r["id"], status="started", error=None)
    return row.task_id


def test_a_move_cut_off_before_it_happened_is_not_repeated_and_is_reported_as_unknown(renv):
    task_id = move_then(renv, "x", crash_before=True)
    assert [r["status"] for r in renv.rows()] == ["started"]
    approver = FakeApprover()
    llm = FakeLLM(reply(finish("failed", "unknown")))
    r = resume(renv, second_process(renv, approver), llm, task_id)
    assert approver.requests == []  # not asked again, not run again
    assert (renv.root / "a.txt").exists() and not (renv.root / "b.txt").exists()
    assert [a.status for a in r.actions] == ["interrupted"]
    told = json.loads(llm.seen[0][-1]["content"])
    assert "unknown" in told["error"] and told["audit_id"] == 1
    assert "may have run partly or fully" in format_report(r)


def test_a_move_cut_off_after_it_happened_is_not_repeated_either(renv):
    task_id = move_then(renv, "x")
    assert (renv.root / "b.txt").exists()
    approver = FakeApprover()
    r = resume(renv, second_process(renv, approver), FakeLLM(reply(finish("failed", "x"))), task_id)
    assert approver.requests == [] and (renv.root / "b.txt").exists()
    assert [a.status for a in r.actions] == ["interrupted"]
    assert [row["status"] for row in renv.rows()] == ["started"]  # the audit log still says so


def test_a_call_that_finished_but_whose_result_was_not_saved_gets_its_recorded_status(renv):
    (renv.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})
    real = renv.executor.commit

    def commit_then_die(prepared):
        real(prepared)
        raise Crash

    renv.executor.commit = commit_then_die
    with pytest.raises(Crash):
        go(renv, FakeLLM(reply(move)))
    (row,) = renv.store.all()
    approver = FakeApprover()
    llm = FakeLLM(reply(finish("done", "moved", [1])))
    r = resume(renv, second_process(renv, approver), llm, row.task_id)
    assert approver.requests == [] and r.actions[0].status == "ok" and r.status == "done"
    told = json.loads(llm.seen[0][-1]["content"])
    assert told["status"] == "ok" and "saved the result" in json.dumps(told["untrusted_data"])


def test_a_read_that_needs_no_prompt_is_simply_repeated(renv):
    real = renv.executor.commit
    n = []

    def die_once(prepared):
        n.append(1)
        raise Crash

    renv.executor.commit = die_once
    with pytest.raises(Crash):
        go(renv, FakeLLM(reply(call("fs__list_dir", {"path": str(renv.root)}))))
    renv.executor.commit = real
    (row,) = renv.store.all()
    llm = FakeLLM(reply(finish("done", "listed", [1])))
    r = resume(renv, second_process(renv), llm, row.task_id)
    assert r.status == "done" and r.actions[0].status == "ok" and r.actions[0].audit_id == 1


def test_the_repeat_counter_does_not_grow_when_a_call_is_prepared_again(renv):
    from ghost.agent.record import Limits

    (renv.root / "a.txt").write_text("x")

    def move():
        return call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})

    ex1 = renv.executor

    def die(prepared):
        raise Crash

    ex1.commit = die
    with pytest.raises(Crash):
        go(renv, FakeLLM(reply(move())))
    (row,) = renv.store.all()
    # three resumes, each dying before the action: the same call is prepared three times
    for _ in range(3):
        ex = second_process(renv)
        ex.commit = die
        with pytest.raises(Crash):
            resume(renv, ex, FakeLLM(), row.task_id)
    r = resume(
        renv,
        second_process(renv),
        FakeLLM(reply(finish("failed", "x"))),
        row.task_id,
        limits=Limits(same_call=2),
    )
    assert r.status == "failed" and r.actions[0].status == "ok" and (renv.root / "b.txt").exists()


def test_every_step_of_a_task_runs_on_the_calling_thread(renv):
    """Plan section 2: a Playwright page opened in one step must be usable in the next, and
    Ctrl+C must arrive: both need the steps to run on the main thread."""
    import threading

    from ghost.tools.base import FsPath, RiskTier, Tool, ToolArgs, ToolRegistry

    class A(ToolArgs):
        path: FsPath.read

    seen = []
    registry = ToolRegistry()
    registry.register(
        Tool("fs.where", "d", A, RiskTier.R0, lambda a, c: seen.append(threading.get_ident()) or {})
    )
    (renv.root.parent / "other").mkdir()
    env = make_env(renv.root.parent / "other", registry)
    env.executor.agent_tools = frozenset({"fs.where"})
    llm = FakeLLM(reply(call("fs__where", {"path": str(env.root)})), reply(finish("failed", "x")))
    run_task("t", llm, env.executor, registry, out=io.StringIO())
    assert seen == [threading.get_ident()]


def test_a_task_that_died_before_its_first_saved_step_is_deleted_not_resumed(renv):
    renv.store.register("0123abcd", "never saved anything")
    with pytest.raises(CannotResume, match="before it saved a first step"):
        resume(renv, second_process(renv), FakeLLM(), "0123abcd")
    assert renv.store.get("0123abcd") is None


def test_a_question_cut_off_by_stop_is_no_denial_and_is_asked_again_after_a_resume(renv):
    """Stop at a prompt is not "no": the same call after a resume is asked, not refused as a
    repeat of a denied action, and the model is not told the owner refused."""
    (renv.root / "a.txt").write_text("x")

    def move():
        return call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})

    def stop_at_the_prompt(request):
        renv.cancel.cancel()
        from ghost.security.approval import ApprovalResult

        return ApprovalResult(False, request.ops_hash, "cancelled")

    renv.approver.ask = stop_at_the_prompt
    r = go(renv, FakeLLM(reply(move())))
    assert r.status == "cancelled" and r.resumable
    approver = FakeApprover()
    llm = FakeLLM(
        reply(move()), reply(finish("done", "moved", [3]))
    )  # row 2 closed the stopped stretch
    r2 = resume(renv, second_process(renv, approver), llm, r.task_id)
    assert r2.status == "done" and (renv.root / "b.txt").exists() and len(approver.requests) == 1
    told = json.loads(llm.seen[0][-1]["content"])
    assert told["status"] == "cancelled" and "not answered" in told["error"]
    assert "denied_by" not in told


def test_an_unanswered_prompt_does_not_count_as_a_denial_either(renv):
    from ghost.security.approval import ApprovalResult

    class Away:
        def ask(self, request):
            return ApprovalResult(False, request.ops_hash, "timed out", unattended=True)

    renv.executor.approver = Away()
    (renv.root / "t.txt").write_text("x")
    r = go(renv, FakeLLM(reply(call("fs__read_text", {"path": str(renv.root / "t.txt")}))))
    assert r.status == "stopped" and r.resumable
    # ... so three more denials are still needed to end the resumed task for good
    from ghost.agent.graph import _load, _open

    conn, saver = _open(renv.store, r.task_id)
    try:
        values = _load(conn, saver, r.task_id)
    finally:
        conn.close()
    assert values["user_denials"] == 0 and values["denied_by_user"] == []
    assert values["seen"] == {next(iter(values["seen"])): 0}


# --- review round 1 (A83-A93) ---------------------------------------------------------------


def _moving_task(env):
    """A task that moves a file and finishes: the last state holds one action."""
    (env.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    return FakeLLM(reply(move), reply(finish("done", "moved it", [1])))


def _assert_the_report_is_true(r):
    assert r.status == "done" and r.model_calls == 2
    assert [(a.tool, a.status) for a in r.actions] == [("fs.move", "ok")]
    assert "no tool was run" not in format_report(r)


def test_a_lock_file_that_cannot_be_deleted_does_not_lose_the_report(renv, monkeypatch):
    """A83: another program (a scanner, `ghost tasks`) has the lock file open."""
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self.suffix == ".lock":
            raise PermissionError(32, "in use by another process")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    _assert_the_report_is_true(go(renv, _moving_task(renv)))


def test_a_locked_database_at_the_end_does_not_lose_the_report_and_says_what_is_left(
    renv, monkeypatch
):
    import sqlite3

    def locked(self, task_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(TaskStore, "remove", locked)
    out = io.StringIO()
    r = go(renv, _moving_task(renv), out=out)
    _assert_the_report_is_true(r)
    assert f"ghost forget {r.task_id}" in out.getvalue()  # D35: the owner learns what may be left


def test_a_second_ctrl_c_during_the_clean_up_does_not_lose_the_report(renv, monkeypatch):
    def interrupted(self, task_id):
        raise KeyboardInterrupt

    monkeypatch.setattr(TaskStore, "remove", interrupted)
    out = io.StringIO()
    r = go(renv, _moving_task(renv), out=out)
    _assert_the_report_is_true(r)
    assert f"ghost forget {r.task_id}" in out.getvalue()


def test_a_saved_state_that_cannot_be_read_at_the_end_does_not_make_the_report_false(
    renv, monkeypatch
):
    from langgraph.pregel import Pregel

    def broken(self, *a, **kw):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(Pregel, "get_state", broken)
    _assert_the_report_is_true(go(renv, _moving_task(renv)))


def test_a_failed_save_right_after_the_action_still_lists_the_action(renv, monkeypatch):
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    real = SqliteSaver.put

    def put(self, *a, **kw):
        if (renv.root / "b.txt").exists():  # the move has happened: the next save fails
            raise sqlite3.OperationalError("disk is full")
        return real(self, *a, **kw)

    monkeypatch.setattr(SqliteSaver, "put", put)
    r = go(renv, _moving_task(renv))
    assert r.status == "unfinished" and "unexpected error" in r.reason
    assert [(a.tool, a.status) for a in r.actions] == [("fs.move", "ok")]
    assert "no tool was run" not in format_report(r)


def test_resume_also_returns_the_report_when_the_clean_up_fails(renv, monkeypatch):
    r = stopped_after_one_move(renv)

    def locked(self, task_id):
        raise OSError("disk error")

    monkeypatch.setattr(TaskStore, "remove", locked)
    out = io.StringIO()
    llm = FakeLLM(reply(finish("done", "moved it", [1])))
    r2 = resume(renv, second_process(renv), llm, r.task_id, out=out)
    assert r2.status == "done" and r2.actions[0].status == "ok"
    assert f"ghost forget {r.task_id}" in out.getvalue()


def _forged_ext(command):
    import ormsgpack

    # "call os.system(command)": the extension type that LangGraph's loader turns into a call
    return ormsgpack.Ext(0, ormsgpack.packb(["os", "system", command]))


@pytest.mark.parametrize("table", ["checkpoints", "writes"])
def test_forged_code_in_the_database_is_never_run(renv, tmp_path, table):
    """A85: the serializer's allow-list. Without it, `ghost resume` ran this command."""
    import sqlite3

    import ormsgpack

    from ghost.agent.graph import _SERDE

    r = stopped_after_one_move(renv)
    marker = tmp_path / "forged.txt"
    forged = _forged_ext(f'echo ran> "{marker}"')
    conn = sqlite3.connect(renv.store.db_path(r.task_id))
    try:
        cid, kind, blob = conn.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints WHERE thread_id = ? "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (r.task_id,),
        ).fetchone()
        if table == "checkpoints":
            checkpoint = _SERDE.loads_typed((kind, blob))
            checkpoint["channel_values"]["task"] = forged
            conn.execute(
                "UPDATE checkpoints SET type = 'msgpack', checkpoint = ? "
                "WHERE thread_id = ? AND checkpoint_id = ?",
                (ormsgpack.packb(checkpoint, option=ormsgpack.OPT_NON_STR_KEYS), r.task_id, cid),
            )
        else:
            conn.execute(
                "INSERT INTO writes (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, "
                "idx, channel, type, value) "
                "VALUES (?, '', ?, 'forged', '', 0, 'task', 'msgpack', ?)",
                (r.task_id, cid, ormsgpack.packb(forged)),
            )
        conn.commit()
    finally:
        conn.close()
    with contextlib.suppress(CannotResume):  # refusing, or going on with the command as plain text
        resume(renv, second_process(renv), FakeLLM(reply(finish("failed", "x"))), r.task_id)
    assert not marker.exists()


def test_a_move_cut_off_by_ctrl_c_after_the_yes_is_not_asked_again(renv):
    """A85: approved and then cut off (`approved=1`, `cancelled`) may have run: not repeated."""
    from ghost.tools import filesystem as fs_mod

    (renv.root / "a.txt").write_text("x")
    move = call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})
    real = fs_mod._do_move

    def second_ctrl_c(*a, **kw):
        raise KeyboardInterrupt

    fs_mod._do_move = second_ctrl_c
    try:
        r = go(renv, FakeLLM(reply(move)))
    finally:
        fs_mod._do_move = real
    assert r.status == "cancelled" and r.resumable
    assert [(row["status"], row["approved"]) for row in renv.rows()] == [("cancelled", 1)]
    approver = FakeApprover()
    r2 = resume(
        renv, second_process(renv, approver), FakeLLM(reply(finish("failed", "x"))), r.task_id
    )
    assert approver.requests == [] and [a.status for a in r2.actions] == ["interrupted"]


def test_a_step_is_saved_before_the_next_one_starts(renv, monkeypatch):
    """A85: `durability="sync"`. With the default the action runs while the step before it is
    still being written."""
    import time

    from langgraph.checkpoint.sqlite import SqliteSaver

    events, real_put, real_commit = [], SqliteSaver.put, renv.executor.commit

    def slow_put(self, *a, **kw):
        events.append("save starts")
        time.sleep(0.15)
        out = real_put(self, *a, **kw)
        events.append("save ends")
        return out

    def commit(prepared):
        events.append("action")
        return real_commit(prepared)

    monkeypatch.setattr(SqliteSaver, "put", slow_put)
    renv.executor.commit = commit
    go(renv, _moving_task(renv))
    before = events[: events.index("action")]
    assert before and before[-1] == "save ends"
    assert before.count("save starts") == before.count("save ends")


def test_the_time_before_a_stop_still_counts_after_a_resume(renv):
    """A85: `base_seconds`. Without it every resume would start a new 10 minutes."""
    from ghost.agent.record import Limits

    now = [0.0]

    def stop_after_500_seconds(n):
        if n == 2:
            now[0] = 500.0
            renv.cancel.cancel()

    llm = FakeLLM(
        reply(call("sys__info", {})),
        reply(call("sys__info", {"x": 1})),
        on_chat=stop_after_500_seconds,
    )
    r = go(renv, llm, clock=lambda: now[0])
    assert r.resumable and r.seconds == 500.0

    def another_200(n):
        now[0] += 200.0

    llm2 = FakeLLM(reply(call("sys__info", {"y": 2})), on_chat=another_200)
    r2 = resume(
        renv,
        second_process(renv),
        llm2,
        r.task_id,
        limits=Limits(seconds=600),
        clock=lambda: now[0],
    )
    assert r2.status == "unfinished" and "time limit" in r2.reason and r2.seconds == 700.0


class _Answers:
    """An approver that gives the listed answers in order."""

    def __init__(self, *answers: bool) -> None:
        self.answers, self.requests = list(answers), []

    def ask(self, request):
        from ghost.security.approval import ApprovalResult

        self.requests.append(request)
        return ApprovalResult(self.answers.pop(0), request.ops_hash, "not approved")


def _snapshot(path, to):
    import sqlite3

    src, dst = sqlite3.connect(path), sqlite3.connect(to)
    src.backup(dst)
    src.close(), dst.close()


def test_an_older_tasks_db_that_misses_more_than_one_call_is_refused(renv, tmp_path):
    """A86: skipped calls use up a number but leave no audit row; after an old copy is put back a
    new call could get such a number, and the earlier row would never be found."""
    import sqlite3

    def move(a, b):
        return call(
            "fs__move", {"src": str(renv.root / f"{a}.txt"), "dst": str(renv.root / f"{b}.txt")}
        )

    for n in "abc":
        (renv.root / f"{n}.txt").write_text(n)
    old = tmp_path / "old_tasks.db"

    def at_the_start(n):
        if n == 1:
            path = renv.store.db_path(renv.store.all()[0].task_id)
            conn = sqlite3.connect(path)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            _snapshot(path, old)  # the copy of a backup: before the first reply
        if n == 3:
            renv.cancel.cancel()

    renv.executor.approver = _Answers(False, True)  # the first move is denied, the second runs
    llm = FakeLLM(
        reply(move("a", "x"), move("b", "y"), move("c", "z")),  # 1 denied, 2 and 3 skipped
        reply(move("b", "d")),  # call number 4 runs
        reply(call("sys__info", {})),
        on_chat=at_the_start,
    )
    r = go(renv, llm)
    assert r.resumable and (renv.root / "d.txt").exists()
    # put the old copy back, and the file the model will move again
    path = renv.store.db_path(r.task_id)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    _snapshot(old, path)
    (renv.root / "b.txt").write_text("b again")
    approver = FakeApprover()
    with pytest.raises(CannotResume, match="older than the audit log") as e:
        resume(renv, second_process(renv, approver), FakeLLM(reply(move("b", "d"))), r.task_id)
    assert "ghost forget" in str(e.value)
    assert approver.requests == [] and (renv.root / "b.txt").exists()
    assert renv.store.get(r.task_id) is not None  # it stays until `ghost forget` or expiry


@pytest.mark.parametrize("scenario", ["skipped", "rejected_finish", "denial"])
def test_normal_resumes_are_not_refused_as_older_than_the_audit_log(renv, scenario):
    (renv.root / "a.txt").write_text("a")
    (renv.root / "b.txt").write_text("b")

    def move(a, b):
        return call(
            "fs__move", {"src": str(renv.root / f"{a}.txt"), "dst": str(renv.root / f"{b}.txt")}
        )

    stop = lambda n: renv.cancel.cancel() if n == 2 else None  # noqa: E731
    if scenario == "skipped":  # a denied call, then two calls that were skipped
        renv.executor.approver = _Answers(False)
        first = reply(move("a", "x"), move("b", "y"), call("sys__info", {}))
    elif scenario == "rejected_finish":  # a `finish` takes no number
        first = reply(finish("done", "no proof", [99]))
    else:
        renv.executor.approver = _Answers(False)
        first = reply(move("a", "x"))
    r = go(renv, FakeLLM(first, reply(call("sys__info", {"x": 1})), on_chat=stop))
    assert r.resumable
    r2 = resume(
        renv, second_process(renv), FakeLLM(reply(finish("failed", "done here"))), r.task_id
    )
    assert r2.status == "failed"


def _saved(env, task_id):
    from ghost.agent.graph import _load, _open

    conn, saver = _open(env.store, task_id)
    try:
        return _load(conn, saver, task_id)
    finally:
        conn.close()


def test_unanswered_prompts_do_not_use_up_the_failed_call_limit_and_are_not_shown_as_denials(renv):
    """A87: an absence is no failure; and a prompt ended by Stop is not "denied by you"."""
    from ghost.security.approval import ApprovalResult

    class Away:
        def ask(self, request):
            return ApprovalResult(False, request.ops_hash, "timed out", unattended=True)

    renv.executor.approver = Away()
    (renv.root / "t.txt").write_text("x")
    read = call("fs__read_text", {"path": str(renv.root / "t.txt")})
    r = go(renv, FakeLLM(reply(read)))
    assert r.status == "stopped" and r.resumable
    for _ in range(3):  # the owner is away three times
        r = resume(renv, second_process(renv, Away()), FakeLLM(reply(read)), r.task_id)
        assert r.status == "stopped" and r.resumable
    assert _saved(renv, r.task_id)["failed_in_a_row"] == 0
    # back again: one real failure is one failure, not the fifth
    r2 = resume(
        renv,
        second_process(renv),
        FakeLLM(
            reply(call("fs__list_dir", {"path": str(renv.root / "nope")})),
            reply(finish("failed", "no such folder")),
        ),
        r.task_id,
    )
    assert r2.status == "failed" and r2.summary == "no such folder"


def test_a_prompt_ended_by_stop_is_not_shown_as_denied_by_you(renv):
    from ghost.security.approval import ApprovalResult

    env = renv

    (env.root / "s.txt").write_text("x")

    def stop_at_the_prompt(request):
        env.cancel.cancel()
        return ApprovalResult(False, request.ops_hash, "cancelled")

    env.approver.ask = stop_at_the_prompt
    r = go(env, FakeLLM(reply(call("fs__read_text", {"path": str(env.root / "s.txt")}))))
    (a,) = r.actions
    assert (a.status, a.denied_by, a.error) == ("cancelled", None, "not answered")
    assert "denied by you" not in format_report(r)


def test_a_denied_long_batch_is_still_refused_when_repeated_after_a_crash(renv):
    """A88: the audit log is cut at 4,096 characters; the key of the repeat rule must not come
    from it when the call is certainly the same one."""
    moves = []
    batch = None
    while batch is None or len(batch.arguments) <= 4096:  # as long as it takes: the temp path
        i = len(moves)  # is longer on Windows than on Linux (A136)
        (renv.root / f"file_number_{i}.txt").write_text("x")
        moves.append(
            {
                "src": str(renv.root / f"file_number_{i}.txt"),
                "dst": str(renv.root / f"moved_file_number_{i}.txt"),
            }
        )
        batch = call("fs__move_batch", {"moves": moves})
    assert len(batch.arguments) > 4096
    renv.approver.approve = False
    real = renv.executor.commit

    def die_after_the_answer(prepared):
        real(prepared)
        raise Crash

    renv.executor.commit = die_after_the_answer
    with pytest.raises(Crash):
        go(renv, FakeLLM(reply(batch)))
    renv.executor.commit = real
    (row,) = renv.store.all()
    approver = FakeApprover(approve=False)
    again = call("fs__move_batch", {"moves": moves})
    r = resume(renv, second_process(renv, approver), FakeLLM(reply(again)), row.task_id)
    assert r.status == "stopped" and "repeated an action you denied" in r.reason
    assert approver.requests == []  # not asked a second time


def test_values_the_storage_cannot_hold_do_not_end_the_task(renv):
    """A89: the model is not trusted to send numbers or text that SQLite can hold."""
    bad = finish("failed", "x", [10**30])
    r = go(renv, FakeLLM(reply(bad), reply(finish("failed", "cannot do it"))))
    assert r.status == "failed" and r.summary == "cannot do it"

    from ghost.agent.graph import run_task

    r2 = run_task(
        "look at \ud800 this",
        FakeLLM(reply(finish("done", "ok"))),
        renv.executor,
        renv.registry,
        out=io.StringIO(),
        store=renv.store,
        llm_url=URL,
        llm_model=MODEL,
    )
    assert r2.status == "done"


def test_a_forged_end_state_cannot_be_resumed_and_does_not_crash(renv):
    """A90: `final` is checked like every other field."""
    r = stopped_after_one_move(renv)
    _edit_state(renv, r.task_id, final={"resumable": True}, phase="prepare")
    with pytest.raises(CannotResume):
        resume(renv, second_process(renv), FakeLLM(), r.task_id)


def test_the_state_no_longer_holds_a_copy_of_the_prompt(renv):
    """A93: the prompt comes from the executor's memory; nothing of it is saved."""
    from ghost.agent.graph import TaskState

    assert "shown" not in TaskState.model_fields


def test_releasing_a_lock_whose_file_cannot_be_deleted_does_not_raise(renv, monkeypatch):
    """A83, on its own: `release` must tolerate a lock file that another program has open."""
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self.suffix == ".lock":
            raise PermissionError(32, "in use by another process")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    handle = renv.store.lock("0123abcd")  # no row for this id: release wants to delete the file
    assert handle is not None
    renv.store.release(handle, "0123abcd")
    assert renv.store.lock("0123abcd") is not None  # the lock itself was given up


# --- review round 2 (A94-A96) ---------------------------------------------------------------


def test_an_old_copy_with_only_the_task_row_is_refused_when_the_audit_log_shows_a_move(renv):
    """A94: "nothing was saved" is not "nothing happened". The audit log knows of the move."""
    import sqlite3

    r = stopped_after_one_move(renv)
    assert (renv.root / "b.txt").exists()
    conn = sqlite3.connect(renv.store.db_path(r.task_id))  # tasks.db as it was before step one
    conn.execute("DELETE FROM checkpoints")
    conn.execute("DELETE FROM writes")
    conn.commit()
    conn.close()
    approver = FakeApprover()
    with pytest.raises(CannotResume, match="older than the audit log") as e:
        resume(renv, second_process(renv, approver), FakeLLM(), r.task_id)
    assert "ghost forget" in str(e.value) and approver.requests == []
    assert renv.store.get(r.task_id) is not None  # it stays, and says why


def test_ctrl_c_while_the_browser_is_being_closed_does_not_lose_the_report(renv, monkeypatch):
    """A95: `end_task()` at the end of a task closes the browser; a second Ctrl+C there."""
    real, calls = renv.executor.end_task, []

    def end_task():
        calls.append(1)
        if len(calls) > 1:  # the first call is the one at the start of a task
            raise KeyboardInterrupt
        real()

    monkeypatch.setattr(renv.executor, "end_task", end_task)
    _assert_the_report_is_true(go(renv, _moving_task(renv)))


def test_the_count_of_unusable_replies_continues_after_a_resume(renv):
    """A95/A93: `text_only` is a counter like the others (D36)."""
    r = stopped_after_one_move(renv)
    _edit_state(renv, r.task_id, text_only=1)  # one reply without a tool call so far
    r2 = resume(renv, second_process(renv), FakeLLM(reply(text="the files are moved")), r.task_id)
    assert r2.status == "unfinished" and "never called finish" in r2.reason


def test_an_unanswered_change_does_not_reset_the_count_of_a_read(renv):
    """D24 (2026-12-20): only a call that ran or may have run lets the model look again."""
    from ghost.security.approval import ApprovalResult

    class Away:
        def ask(self, request):
            return ApprovalResult(False, request.ops_hash, "timed out", unattended=True)

    (renv.root / "a.txt").write_text("x")
    look = call("fs__list_dir", {"path": str(renv.root)})
    move = call("fs__move", {"src": str(renv.root / "a.txt"), "dst": str(renv.root / "b.txt")})
    renv.executor.approver = Away()
    r = go(renv, FakeLLM(reply(look), reply(move)))
    assert r.status == "stopped" and r.resumable
    assert list(_saved(renv, r.task_id)["seen"].values()) == [1, 0]  # the look is still counted
