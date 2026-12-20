"""The executor in two halves (Phase 4, plan section 3): prepare, ask, commit."""

import sqlite3

import pytest
from conftest import make_env

from ghost.security.approval import ApprovalResult
from ghost.storage import AuditLog


def _env(tmp_path):
    env = make_env(tmp_path)
    env.executor.agent_tools = frozenset({"fs.move", "sys.info", "fs.list_dir"})
    return env


def _move(env, name="a.txt"):
    (env.root / name).write_text("x")
    return "fs.move", {"src": str(env.root / name), "dst": str(env.root / ("moved_" + name))}


def test_prepare_changes_nothing_and_writes_no_row_while_waiting_for_an_answer(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    p = env.executor.prepare(tool, args, caller="agent", task_id="t1", call_id="1")
    assert p.final is None and p.request is not None
    assert (env.root / "a.txt").exists() and not (env.root / "moved_a.txt").exists()
    assert env.rows() == [] and env.approver.requests == []


def test_a_call_that_needs_no_answer_is_ready_after_prepare(tmp_path):
    env = _env(tmp_path)
    p = env.executor.prepare("sys.info", {}, caller="agent")
    assert p.final is None and p.request is None
    assert env.executor.commit(p).ok


def test_denied_and_invalid_calls_end_in_prepare_with_their_row(tmp_path):
    env = _env(tmp_path)
    denied = env.executor.prepare("fs.list_dir", {"path": str(env.outside)}, caller="test")
    invalid = env.executor.prepare("fs.list_dir", {"path": 5}, caller="test")
    assert denied.final.status == "denied" and invalid.final.status == "invalid"
    assert [r["status"] for r in env.rows()] == ["denied", "invalid"]
    assert denied.final.audit_id == 1 and invalid.final.audit_id == 2


def test_commit_without_an_answer_is_denied_and_runs_nothing(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    p = env.executor.prepare(tool, args, caller="agent")
    obs = env.executor.commit(p)
    assert obs.status == "denied" and "no answer" in obs.error
    assert (env.root / "a.txt").exists()
    assert [r["status"] for r in env.rows()] == ["denied"]


def test_the_three_steps_move_the_file_and_leave_one_row_with_the_ids(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    p = env.executor.prepare(tool, args, caller="agent", task_id="t1", call_id="7")
    env.executor.ask(p)
    obs = env.executor.commit(p)
    assert obs.ok and obs.verified is True and (env.root / "moved_a.txt").exists()
    (row,) = env.rows()
    assert row["status"] == "ok" and row["task_id"] == "t1" and row["call_id"] == "7"
    assert env.audit.find_call("t1", "7")["id"] == row["id"]
    assert env.audit.find_call("t1", "8") is None and env.audit.find_call("t2", "7") is None


def test_an_answer_for_other_operations_is_refused(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    p = env.executor.prepare(tool, args, caller="agent")
    p.answer = ApprovalResult(True, "0" * 64)
    assert env.executor.commit(p).status == "denied"
    assert (env.root / "a.txt").exists()


def test_a_failing_approver_is_a_denial(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    env.approver.ask = lambda request: (_ for _ in ()).throw(RuntimeError("boom"))
    obs = env.executor.execute(tool, args, caller="agent")
    assert obs.status == "denied" and "approval failed: RuntimeError" in obs.error


def test_a_held_call_is_taken_once_and_a_forged_token_gets_nothing(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    ex = env.executor
    p = ex.prepare(tool, args, caller="agent")
    token = ex.hold(p)
    assert ex.holds(token) and not ex.holds("deadbeef") and not ex.holds(None)
    assert ex.take("deadbeef") is None and ex.take(["x"]) is None
    assert ex.take(token) is p
    assert ex.take(token) is None and not ex.holds(token)  # single use


def test_holding_another_call_forgets_the_first(tmp_path):
    env = _env(tmp_path)
    ex = env.executor
    first = ex.hold(ex.prepare("sys.info", {}, caller="agent"))
    second = ex.hold(ex.prepare("sys.info", {}, caller="agent"))
    assert not ex.holds(first) and ex.holds(second)


def test_the_policy_is_asked_again_for_a_call_that_waited_between_the_halves(tmp_path):
    env = _env(tmp_path)
    ex = env.executor
    p = ex.prepare("fs.list_dir", {"path": str(env.root)}, caller="agent")
    ex.hold(p)
    ex.agent_tools = frozenset()  # the tool was withdrawn during the pause
    obs = ex.commit(p)
    assert obs.status == "denied" and not obs.ok and "not available to the agent" in obs.error


def test_the_policy_is_asked_again_after_the_answer_for_a_held_request(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    ex = env.executor
    p = ex.prepare(tool, args, caller="agent")
    ex.ask(p)
    (env.root / "moved_a.txt").write_text("someone else got there")  # the destination now exists
    obs = ex.commit(p)
    assert obs.status in ("denied", "error") and (env.root / "a.txt").exists()


def test_abandon_leaves_a_cancelled_row_and_nothing_else(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)
    p = env.executor.prepare(tool, args, caller="agent", task_id="t", call_id="1")
    env.executor.abandon(p)
    assert [r["status"] for r in env.rows()] == ["cancelled"] and (env.root / "a.txt").exists()


def test_ctrl_c_at_the_prompt_in_execute_still_finishes_the_audit_row(tmp_path):
    env = _env(tmp_path)
    tool, args = _move(env)

    def boom(request):
        raise KeyboardInterrupt

    env.approver.ask = boom
    with pytest.raises(KeyboardInterrupt):
        env.executor.execute(tool, args, caller="agent")
    assert [r["status"] for r in env.rows()] == ["cancelled"]


# --- the audit log gets two columns (an old database is extended, not rebuilt) ---------------

_OLD_SCHEMA = """
CREATE TABLE audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, caller TEXT NOT NULL,
    tool TEXT NOT NULL, risk INTEGER, args_json TEXT, decision TEXT, reason TEXT,
    approved INTEGER, ops_hash TEXT, status TEXT NOT NULL, verified INTEGER, error TEXT,
    duration_ms INTEGER
)
"""


def test_an_audit_log_from_before_phase_4_is_extended_and_keeps_its_rows(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO audit (ts, caller, tool, status) VALUES ('2026-01-01', 'cli', 'fs.move', 'ok')"
    )
    conn.commit()
    conn.close()

    log = AuditLog(path)
    (old,) = log.latest()
    assert old["tool"] == "fs.move" and old["task_id"] is None and old["call_id"] is None
    new_id = log.record(caller="agent", tool="sys.info", status="ok", task_id="t", call_id="1")
    assert log.find_call("t", "1")["id"] == new_id
    AuditLog(path)  # opening it again does not fail (the columns exist now)
    assert len(AuditLog(path).latest()) == 2


def test_the_d29_mark_can_be_rebuilt_from_the_audit_log(tmp_path):
    log = AuditLog(tmp_path / "a.db")
    log.record(caller="agent", tool="fs.read_text", risk=1, status="started", task_id="t")
    log.record(caller="agent", tool="browser.read", risk=1, status="ok", task_id="u")
    log.record(caller="agent", tool="fs.read_text", risk=1, status="denied", task_id="v")
    log.record(caller="agent", tool="fs.list_dir", risk=0, status="ok", task_id="w")
    assert log.read_private("t") is True
    assert [log.read_private(t) for t in "uvw"] == [False, False, False]
