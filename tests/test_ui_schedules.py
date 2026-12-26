"""Resume, delete and scheduled runs through the page's session (Phase 9f): the real executor and
loop with the fake model, a made-up clock, and no waiting for the time of a schedule."""

import json
import threading
from datetime import datetime, timedelta

import pytest
from fake_llm import FakeLLM, call, finish, reply
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from ui_support import (
    ORIGIN,
    PORT,
    TOKEN,
    Ui,
    make_launch,
    make_ui,
    wait_until_idle,
)

from ghost import schedules, undo
from ghost.agent.ending import SUMMARY_NOT_KEPT
from ghost.agent.graph import run_task
from ghost.agent.store import TaskStore
from ghost.api.messages import summarize
from ghost.api.server import _timer, create_app
from ghost.api.session import UiSession

pytestmark = pytest.mark.usefixtures("loopback")


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 28, 8, 0)  # a Monday

    def __call__(self):
        return self.now

    def at(self, hour, minute=0, day=0):
        self.now = datetime(2026, 12, 28, hour, minute) + timedelta(days=day)


def session_ui(tmp_path, *, timeout=30.0, base: Ui | None = None, launch=None):
    """`ghost ui` as it is wired: settings, saved tasks, a clock the test moves."""
    ui = base or make_ui(tmp_path, FakeLLM())
    env, store = ui.env, TaskStore(ui.env.data)
    if launch is None:
        real = make_launch(env, ui.llm, ui.launched, ui.results)

        def launch(*a, **kw):
            return real(*a, store=store, **kw)

    clock = Clock()
    session = UiSession(
        summarize(env.settings),
        launch,
        approval_timeout=timeout,
        settings=env.settings,
        clock=clock,
    )
    client = TestClient(create_app(session, TOKEN, PORT), base_url=ORIGIN)
    out = Ui(env, session, client, ui.llm, ui.launched, ui.results)
    out.clock, out.store = clock, store
    return out


def move(ui, name="a.txt", to="b.txt"):
    (ui.env.root / name).write_text("hello")
    args = {"src": str(ui.env.root / name), "dst": str(ui.env.root / to)}
    return reply(call("fs__move", args))


def listing(ui):
    return [reply(call("fs__list_dir", {"path": str(ui.env.root)})), done()]


def done(*evidence):
    return reply(finish("done", "all done", list(evidence)))


def answer(sock, approval, approve=True):
    sock.send(
        {
            "type": "answer",
            "id": approval["id"],
            "ops_hash": approval["ops_hash"],
            "approve": approve,
        }
    )


def lists(sock, check=lambda m: True):
    while True:
        msg = sock.until("lists")
        if check(msg):
            return msg


def add(sock, clock=None, **changes):
    msg = {"type": "schedule_add", "task": "list my folder", "kind": "daily", "time": "09:00"}
    sock.send(msg | changes)
    return lists(sock, lambda m: m["schedules"])["schedules"][-1]


def saved_schedules(ui):
    entries, warning = schedules.read(ui.env.data)
    assert warning is None
    return entries


def put(ui, task="list my folder", **changes):
    """A schedule made at the clock's time, straight into the file."""
    s = schedules.new(task, "daily", "09:00", "", 0, ui.clock())
    s = s.model_copy(update=changes)
    schedules.save(ui.env.data, [*saved_schedules(ui), s])
    return s


def tick(ui):
    ui.session.tick()
    wait_until_idle(ui.session)


def audit(ui, prefix):
    return [r for r in ui.env.all_rows() if r["tool"].startswith(prefix)]


def stopped_task(ui, sock, task="move a.txt to b.txt"):
    """A task whose question nobody answers: it is saved, and waits."""
    ui.llm.script = [move(ui)]
    sock.send({"type": "start", "task": task})
    sock.until("approval")
    result = sock.until("result")
    assert result["resumable"], result
    return result["task_id"]


# --- resume and delete ------------------------------------------------------------------------


def test_a_task_nobody_answered_waits_and_resume_asks_again(tmp_path):
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
        (waiting,) = lists(sock, lambda m: m["waiting"])["waiting"]
        assert waiting["id"] == task_id and waiting["task"] == "move a.txt to b.txt"
        assert waiting["reason"] and waiting["updated"].startswith("20")
        assert (ui.env.root / "a.txt").exists()
        sock.until("status")

        ui.session._timeout = 30.0
        ui.llm.script = [move(ui), done()]
        sock.seen.clear()
        sock.send({"type": "resume", "task_id": task_id})
        approval = sock.until("approval")  # asked again: nothing was remembered
        (started,) = sock.of("started")
        assert started == {
            "type": "started",
            "task_id": task_id,
            "text": "move a.txt to b.txt",
            "kind": "resumed",
            "in_chat": True,
        }
        answer(sock, approval)
        result = sock.until("result")
        assert lists(sock)["waiting"] == []
    assert result["outcome"] == "done" and (ui.env.root / "b.txt").exists()
    ran = [r for r in ui.env.rows() if r["tool"] == "fs.move" and r["status"] == "ok"]
    assert len(ran) == 1
    # the resumed turn replaced the stopped one: the open chat has one turn, not two
    assert len(ui.session._turns) == 1 and "ended: done" in ui.session._turns[0]


def test_resume_after_stop(tmp_path):
    ui = session_ui(tmp_path)
    with ui.connect() as sock:
        ui.llm.script = [move(ui)]
        sock.send({"type": "start", "task": "move it"})
        sock.until("approval")
        sock.send({"type": "stop"})
        task_id = sock.until("result")["task_id"]
        sock.until("status")
        ui.llm.script = [move(ui), done()]
        sock.send({"type": "resume", "task_id": task_id})
        answer(sock, sock.until("approval"))
        assert sock.until("result")["outcome"] == "done"


def test_a_task_of_ghost_do_is_listed_and_a_crashed_one_says_so(tmp_path):
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
    ui.store.set_state(task_id, "running")  # as after a kill: nobody holds its lock
    with ui.connect() as sock:
        (waiting,) = lists(sock)["waiting"]
    assert waiting["reason"] == "stopped without a message"
    long = "the model request failed: HTTP 429: Rate limit reached in organization `org_x`"
    ui.store.set_state(task_id, "resumable", long)
    with ui.connect() as sock:  # one short sentence in the list, not the provider's text
        assert (
            "request limit" in (text := lists(sock)["waiting"][0]["reason"]) and "org_x" not in text
        )
    ui.store.set_state(task_id, "running")
    lock = ui.store.lock(task_id)  # another Ghost is running it now
    try:
        with ui.connect() as sock:
            assert lists(sock)["waiting"] == []
            sock.send({"type": "resume", "task_id": task_id})
            assert "running in another Ghost" in sock.until("notice")["text"]
    finally:
        lock.close()


def test_an_unknown_or_expired_task_cannot_be_resumed(tmp_path, monkeypatch):
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
        sock.send({"type": "resume", "task_id": "0badc0de"})
        assert "no saved task" in sock.until("notice")["text"]
    monkeypatch.setattr(TaskStore, "expired", lambda self, now=None: [task_id])
    with ui.connect() as sock:
        assert lists(sock)["waiting"] == []


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "resume", "task_id": "../x"},
        {"type": "resume", "task_id": "0badc0de", "task": "do something else"},
        {"type": "delete_task", "task_id": ""},
        {"type": "schedule_add", "task": " ", "kind": "daily", "time": "09:00"},
        {"type": "schedule_add", "task": "x", "kind": "hourly", "time": "09:00"},
        {"type": "schedule_add", "task": "x", "kind": "daily", "time": "25:00"},
        {"type": "schedule_add", "task": "x", "kind": "daily", "time": "09:00", "since": "2000"},
        {"type": "schedule_run", "id": "0badc0de", "task": "x"},
    ],
)
def test_a_message_that_is_not_exactly_right_closes_the_connection(tmp_path, msg):
    ui = session_ui(tmp_path)
    with ui.connect() as sock:
        lists(sock)
        sock.send(msg)
        with pytest.raises(WebSocketDisconnect) as closed:
            sock.next()
        assert closed.value.code == 1008
    assert ui.launched == [] and saved_schedules(ui) == []


def test_resume_twice_at_once_runs_it_once(tmp_path):
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
        sock.until("status")
        ui.session._timeout = 30.0
        ui.llm.script = [move(ui), done()]
        sock.send({"type": "resume", "task_id": task_id})
        sock.send({"type": "resume", "task_id": task_id})
        assert sock.until("notice")["text"] == "A task is already running."
        answer(sock, sock.until("approval"))
        sock.until("result")
    assert len(ui.launched) == 2  # the start and one resume


def test_resuming_an_older_task_does_not_change_the_open_chat_and_keeps_the_mark(tmp_path):
    ui = session_ui(tmp_path, timeout=0.5)
    (ui.env.root / "note.txt").write_text("private words")
    read = reply(call("fs__read_text", {"path": str(ui.env.root / "note.txt")}))
    with ui.connect() as sock:
        ui.llm.script = [read, move(ui)]
        sock.send({"type": "start", "task": "read and move"})
        answer(sock, sock.until("approval"))  # the read
        sock.until("approval")  # the move: nobody answers
        first = sock.until("result")
        assert first["resumable"] and first["private"]
        sock.until("status")

        ui.llm.script = [*listing(ui)]
        sock.send({"type": "start", "task": "list it"})
        sock.until("result")
        sock.until("status")
        before = (list(ui.session._turns), list(ui.session._turn_ids), ui.session._private)
        assert before[2] is False

        ui.llm.script = [done()]
        sock.seen.clear()
        sock.send({"type": "resume", "task_id": first["task_id"]})
        result = sock.until("result")
    assert sock.of("started")[0]["in_chat"] is False
    assert result["private"] is True  # from Ghost's own list: the resumed task still has it
    assert (ui.session._turns, ui.session._turn_ids, ui.session._private) == before


def test_delete_forgets_the_task_and_its_folder_and_is_audited(tmp_path):
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
        assert ui.store.task_dir(task_id).is_dir()
        sock.send({"type": "delete_task", "task_id": task_id})
        lists(sock, lambda m: not m["waiting"])
        sock.send({"type": "delete_task", "task_id": task_id})
        assert "Not deleted" in sock.until("notice")["text"]
    assert not ui.store.task_dir(task_id).exists() and ui.store.get(task_id) is None
    row = audit(ui, "tasks.delete")[0]
    assert row["caller"] == "ui" and row["task_id"] is None


# --- making and changing schedules ------------------------------------------------------------


def test_add_switch_and_delete_are_audited(tmp_path):
    ui = session_ui(tmp_path)
    with ui.connect() as sock:
        s = add(sock)
        assert s["when"] == "Every day at 09:00" and s["next"] == "2026-12-28 09:00" and s["on"]
        sock.send({"type": "schedule_set", "id": s["id"], "on": False})
        assert lists(sock)["schedules"][0]["next"] == ""
        ui.clock.at(12)
        sock.send({"type": "schedule_set", "id": s["id"], "on": True})
        back = lists(sock)["schedules"][0]
        assert back["next"] == "2026-12-29 09:00"  # 9:00 of today passed while it was off
        tick(ui)
        assert ui.launched == []
        sock.send({"type": "schedule_delete", "id": s["id"]})
        assert lists(sock, lambda m: not m["schedules"])
    rows = audit(ui, "schedules.")
    assert [r["tool"] for r in rows] == [
        "schedules.add",
        "schedules.off",
        "schedules.on",
        "schedules.delete",
    ]
    # not a tool call: no task, no call number, no risk, no decision
    assert all(r["caller"] == "ui" and r["task_id"] is r["call_id"] is r["risk"] for r in rows)
    assert "list my folder" in rows[0]["args_json"]


def test_a_folder_outside_is_refused_when_saved_and_again_when_it_starts(tmp_path):
    ui = session_ui(tmp_path)
    task = r"list C:\elsewhere"  # `named_outside` knows drive paths only (D70), on Linux too
    with ui.connect() as sock:
        sock.send({"type": "schedule_add", "task": task, "kind": "daily", "time": "09:00"})
        assert "Not saved" in sock.until("notice")["text"]
    assert saved_schedules(ui) == []
    put(ui, task=task)  # its folder was removed after it was saved
    ui.clock.at(9)
    tick(ui)
    (s,) = saved_schedules(ui)
    assert ui.launched == [] and s.run.status == "did not start" and "folders" in s.run.report
    assert [r["tool"] for r in audit(ui, "schedules.")] == ["schedules.not_started"]


def test_at_most_ten(tmp_path):
    ui = session_ui(tmp_path)
    for _ in range(10):
        put(ui)
    with ui.connect() as sock:
        sock.send({"type": "schedule_add", "task": "x", "kind": "daily", "time": "09:00"})
        assert "At most 10" in sock.until("notice")["text"]
    assert len(saved_schedules(ui)) == 10


# --- runs ---------------------------------------------------------------------------------------


def test_a_due_run_ends_by_itself_and_its_result_is_kept(tmp_path):
    ui = session_ui(tmp_path)
    put(ui)
    ui.llm.script = listing(ui)
    ui.clock.at(8, 59)
    tick(ui)
    assert ui.launched == []
    ui.clock.at(9)
    tick(ui)  # no page is open
    (s,) = saved_schedules(ui)
    assert ui.launched == ["list my folder"]
    assert (s.last, s.run.status, s.run.task_id) == ("2026-12-28", "done", "")
    assert "fs.list_dir" in s.run.report
    with ui.connect() as sock:  # the browser was closed: the result is there
        (info,) = lists(sock)["schedules"]
    assert info["run"]["status"] == "done" and "fs.list_dir" in info["run"]["report"]
    assert info["next"] == "2026-12-29 09:00"
    ui.clock.at(9, 30)
    tick(ui)
    ui.clock.at(8)  # the clock set back
    tick(ui)
    ui.clock.at(9)
    tick(ui)
    assert len(ui.launched) == 1
    assert [r["tool"] for r in audit(ui, "schedules.")] == ["schedules.start"]


def test_the_start_is_saved_before_the_run_so_a_crash_never_starts_it_twice(tmp_path):
    seen = []

    def crash(*a, **kw):
        (s,) = schedules.read(tmp_path / "data")[0] or saved_schedules(ui)
        seen.append((s.last, s.run.status))
        raise RuntimeError("Ghost died here")

    ui = session_ui(tmp_path, launch=crash)
    put(ui)
    ui.clock.at(9)
    tick(ui)
    assert seen == [("2026-12-28", "started")]
    again = session_ui(tmp_path, base=ui, launch=crash)  # the next `ghost ui`
    ui.session.shutdown()
    again.clock.at(9, 1)
    tick(again)
    assert len(seen) == 1


def test_a_run_waits_for_a_busy_server_and_is_missed_after_an_hour(tmp_path):
    ui = session_ui(tmp_path)
    put(ui)
    with ui.connect() as sock:
        ui.llm.script = [move(ui)]
        sock.send({"type": "start", "task": "move it"})
        sock.until("approval")
        ui.clock.at(9)
        ui.session.tick()
        ui.clock.at(9, 59)
        ui.session.tick()
        assert saved_schedules(ui)[0].last == ""  # it waits, nothing is noted yet
        ui.clock.at(10, 1)
        ui.session.tick()
        (s,) = saved_schedules(ui)
        assert "Missed the run of 2026-12-28 09:00" in s.note and s.last == "2026-12-28"
        sock.send({"type": "stop"})
        sock.until("result")
        sock.until("status")
        # "Run now" still works, and does not use up tomorrow's run
        ui.llm.script = listing(ui)
        sock.send({"type": "schedule_run", "id": s.id})
        sock.until("result")
        sock.until("status")
    (s,) = saved_schedules(ui)
    assert s.note == "" and s.run.status == "done" and s.last == "2026-12-28"
    assert [r["tool"] for r in audit(ui, "schedules.")] == ["schedules.missed", "schedules.start"]


def test_two_due_at_once_run_one_after_the_other(tmp_path):
    ui = session_ui(tmp_path)
    put(ui, task="first")
    put(ui, task="second")
    ui.clock.at(9)
    ui.llm.script = listing(ui)
    tick(ui)
    assert ui.launched == ["first"]
    ui.llm.script = listing(ui)
    tick(ui)
    assert ui.launched == ["first", "second"]


def test_a_run_that_asks_waits_and_the_next_is_skipped_until_it_is_resumed(tmp_path):
    ui = session_ui(tmp_path, timeout=0.3)
    put(ui, task="move a.txt to b.txt")
    ui.clock.at(9)
    ui.llm.script = [move(ui)]
    tick(ui)
    (s,) = saved_schedules(ui)
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    assert s.run.task_id and s.run.status == "stopped"

    ui.clock.at(9, day=1)
    tick(ui)
    (s,) = saved_schedules(ui)
    assert len(ui.launched) == 1 and "Skipped" in s.note and s.last == "2026-12-29"

    with ui.connect() as sock:
        (info,) = lists(sock)["schedules"]
        assert info["run"]["waiting"]
        sock.send({"type": "schedule_run", "id": s.id})
        assert "still waits" in sock.until("notice")["text"]
        ui.session._timeout = 30.0
        ui.llm.script = [move(ui), done()]
        sock.send({"type": "resume", "task_id": s.run.task_id})
        answer(sock, sock.until("approval"))
        sock.until("result")
        sock.until("status")
    (s,) = saved_schedules(ui)
    assert s.run.status == "done" and s.run.task_id == ""  # the resume's result is kept
    assert (ui.env.root / "b.txt").exists()


def test_a_yes_of_an_earlier_run_counts_for_nothing(tmp_path):
    ui = session_ui(tmp_path)
    put(ui, task="move a.txt to b.txt")
    ui.clock.at(9)
    ui.llm.script = [move(ui), done()]
    with ui.connect() as sock:
        ui.session.tick()
        answer(sock, sock.until("approval"))
        sock.until("result")
        sock.until("status")
        (ui.env.root / "b.txt").unlink()
        ui.clock.at(9, day=1)
        ui.llm.script = [move(ui), done()]
        ui.session.tick()
        approval = sock.until("approval")  # asked again
        answer(sock, approval, approve=False)
        sock.until("result")
    assert (ui.env.root / "a.txt").exists()


def test_a_run_interrupted_without_an_id_is_not_piled_on(tmp_path):
    ui = session_ui(tmp_path)
    s = put(ui, run=schedules.Run(at="2026-01-01 09:00:00", status="started"))
    ui.store.register("0badc0de", s.task)
    ui.clock.at(9)
    tick(ui)
    assert ui.launched == [] and "Skipped" in saved_schedules(ui)[0].note


def test_a_scheduled_run_is_a_chat_of_its_own(tmp_path):
    ui = session_ui(tmp_path)
    put(ui)
    with ui.connect() as sock:
        ui.llm.script = listing(ui)
        sock.send({"type": "start", "task": "what is here"})
        sock.until("result")
        sock.until("status")
        before = (list(ui.session._turns), ui.session._private)
        ui.llm.script = listing(ui)
        ui.clock.at(9)
        sock.seen.clear()
        ui.session.tick()
        sock.until("result")
        sock.until("status")
    (started,) = sock.of("started")
    assert (started["kind"], started["task_id"], started["in_chat"]) == ("scheduled", "", False)
    assert (ui.session._turns, ui.session._private) == before
    # no text of the open chat went into it
    assert "what is here" not in json.dumps(ui.llm.seen[-2])  # its first request


def test_a_new_page_is_told_what_is_running(tmp_path):
    ui = session_ui(tmp_path)
    put(ui, task="move a.txt to b.txt")
    ui.llm.script = [move(ui), done()]
    ui.clock.at(9)
    ui.session.tick()
    with ui.connect() as sock:
        assert sock.next()["type"] == "started"  # before the status, which would only guess
        assert sock.next()["running"] is True
        answer(sock, sock.until("approval"))
        sock.until("result")


def test_only_the_first_ghost_ui_runs_and_changes_schedules(tmp_path):
    first = session_ui(tmp_path)
    put(first)
    first.clock.at(8)
    tick(first)  # takes the lock
    second = session_ui(tmp_path, base=first)
    second.clock.at(9)
    tick(second)
    with second.connect() as sock:
        assert "Another `ghost ui`" in lists(sock)["problem"]
        sock.send({"type": "schedule_add", "task": "x", "kind": "daily", "time": "09:00"})
        assert "Another `ghost ui`" in sock.until("notice")["text"]
    assert second.launched == [] and len(saved_schedules(first)) == 1
    first.session.shutdown()
    second.llm.script = listing(second)
    tick(second)  # the first has gone
    assert second.launched == ["list my folder"]


def test_a_damaged_file_is_shown_and_left_alone(tmp_path):
    ui = session_ui(tmp_path)
    (ui.env.data / "schedules.json").write_text("{", encoding="utf-8")
    ui.clock.at(9)
    tick(ui)
    with ui.connect() as sock:
        assert "damaged" in lists(sock)["problem"]
        sock.send({"type": "schedule_add", "task": "x", "kind": "daily", "time": "09:00"})
        assert "Nothing was changed" in sock.until("notice")["text"]
    assert (ui.env.data / "schedules.json").read_text("utf-8") == "{"
    assert ui.launched == []


def test_nothing_starts_while_the_server_is_ending(tmp_path):
    ui = session_ui(tmp_path)
    put(ui)
    ui.clock.at(9)
    ui.session.close()
    tick(ui)
    assert ui.launched == []


def test_the_timer_looks_at_the_clock_and_survives_a_failing_look(tmp_path):
    stop, looks = threading.Event(), []

    class Session:
        def tick(self):
            looks.append(1)
            stop.set()
            raise RuntimeError("one bad look")

    _timer(Session(), stop)
    assert looks == [1]


def test_a_task_of_ghost_do_can_be_resumed_from_the_page(tmp_path):
    ui = session_ui(tmp_path)
    ui.llm.script = [move(ui)]
    ui.env.approver.approve = False

    class Nobody:
        def ask(self, request):
            from ghost.security.approval import ApprovalResult

            return ApprovalResult(False, request.ops_hash, "timed out", True)

    from ghost.agent.messages import agent_tool_names
    from ghost.executor import Executor

    executor = Executor(
        ui.env.registry,
        ui.env.settings,
        ui.env.audit,
        Nobody(),
        agent_tools=agent_tool_names(ui.env.registry, ui.env.settings),
    )
    result = run_task("move it", ui.llm, executor, ui.env.registry, store=ui.store)
    assert result.resumable
    ui.llm.script = [move(ui), done()]
    with ui.connect() as sock:
        (waiting,) = lists(sock)["waiting"]
        sock.send({"type": "resume", "task_id": waiting["id"]})
        answer(sock, sock.until("approval"))
        assert sock.until("result")["outcome"] == "done"


# --- the review's findings ----------------------------------------------------------------------


def test_a_killed_run_is_found_again_waits_and_keeps_the_result_of_its_resume(tmp_path):  # A316
    ui = session_ui(tmp_path, timeout=0.3)
    real, at_the_kill = ui.session._launch, []
    path = ui.env.data / "schedules.json"

    def launch(*a, **kw):
        at_the_kill.append(path.read_bytes())  # "started", no id: all that a kill leaves
        return real(*a, **kw)

    ui.session._launch = launch
    put(ui, task="move a.txt to b.txt")
    ui.clock.now = datetime.now() - timedelta(minutes=5)
    with ui.connect() as sock:
        (s,) = saved_schedules(ui)
        ui.llm.script = [move(ui)]
        sock.send({"type": "schedule_run", "id": s.id})
        sock.until("result")
        sock.until("status")
    ui.session.shutdown()
    path.write_bytes(at_the_kill[0])
    assert saved_schedules(ui)[0].run.task_id == ""

    again = session_ui(tmp_path, base=ui)  # the next `ghost ui`
    with again.connect() as sock:
        msg = lists(sock)
        (waiting,) = msg["waiting"]
        assert msg["schedules"][0]["run"]["waiting"] is True
        (s,) = saved_schedules(again)
        assert (s.run.status, s.run.task_id) == ("interrupted", waiting["id"])
        ui.llm.script = [move(ui), done()]
        sock.send({"type": "resume", "task_id": waiting["id"]})
        answer(sock, sock.until("approval"))
        sock.until("result")
        sock.until("status")
    (s,) = saved_schedules(again)
    assert (s.run.status, s.run.task_id) == ("done", "") and "fs.move" in s.run.report


def test_a_held_lock_file_stops_neither_the_page_nor_the_end_of_a_task(tmp_path, monkeypatch):
    """A327: a run is still to be looked for, and another program holds its task's lock file."""
    ui = session_ui(tmp_path)
    ui.store.register("0badc0de", "read it")
    put(ui, task="read it", run=schedules.Run(at="2026-01-01 09:00:00", status="started"))

    def held(*_):
        raise PermissionError("made up")

    monkeypatch.setattr(TaskStore, "is_running", held)
    ui.llm.script = listing(ui)
    with ui.connect() as sock:
        assert lists(sock)["schedules"][0]["run"]["waiting"] is False
        sock.send({"type": "start", "task": "what is here"})
        sock.until("result")
        while sock.until("status")["running"]:
            pass
    assert saved_schedules(ui)[0].run.status == "started"  # looked for again later


def test_an_unrelated_saved_task_with_the_same_words_does_not_make_a_run_skip(tmp_path):  # A316
    ui = session_ui(tmp_path)
    ui.store.register("0badc0de", "list my folder")  # saved before the run that was cut off
    later = schedules.moment(datetime.now() + timedelta(minutes=5))
    put(ui, run=schedules.Run(at=later, status="started"))
    ui.clock.at(9)
    ui.llm.script = listing(ui)
    with ui.connect() as sock:
        info = lists(sock)["schedules"][0]["run"]
        assert (info["status"], info["waiting"]) == ("interrupted", False)
        ui.session.tick()
        sock.until("result")
    assert ui.launched == ["list my folder"]


def test_the_kept_result_holds_no_text_the_task_read(tmp_path):  # A317
    ui = session_ui(tmp_path)
    (ui.env.root / "diary.txt").write_text("PRIVATE-DIARY-LINE")
    put(ui, task="what is in my diary")
    read = call("fs__read_text", {"path": str(ui.env.root / "diary.txt")})
    ui.llm.script = [reply(read), reply(finish("done", "it says PRIVATE-DIARY-LINE", []))]
    ui.clock.at(9)
    with ui.connect() as sock:
        ui.session.tick()
        answer(sock, sock.until("approval"))
        sock.until("result")
        sock.until("status")
    kept = (ui.env.data / "schedules.json").read_text("utf-8")
    assert "PRIVATE-DIARY-LINE" not in kept and SUMMARY_NOT_KEPT in kept
    assert "fs.read_text" in saved_schedules(ui)[0].run.report


def test_the_page_is_told_when_a_result_cannot_be_saved(tmp_path, monkeypatch):  # A318
    ui = session_ui(tmp_path)
    real, save, refused = ui.session._launch, schedules.save, []

    def refuse_once(*args):
        if not refused:
            refused.append(1)
            raise schedules.ScheduleError("could not save the schedules: held")
        save(*args)

    def launch(*a, **kw):
        result = real(*a, **kw)
        monkeypatch.setattr(schedules, "save", refuse_once)
        return result

    ui.session._launch = launch
    put(ui)
    ui.llm.script = listing(ui)
    ui.clock.at(9)
    with ui.connect() as sock:
        ui.session.tick()
        assert "could not save" in sock.until("notice")["text"]


def test_an_error_after_the_task_does_not_leave_the_session_running(tmp_path, monkeypatch):  # A319
    ui = session_ui(tmp_path)

    def broken(*a):
        raise OSError("made up")

    monkeypatch.setattr(undo, "has_changes", broken)
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    ui.llm.script = listing(ui)
    with ui.connect() as sock:
        sock.until("status")  # the one of connecting
        sock.send({"type": "start", "task": "what is here"})
        assert sock.until("status")["running"]
        while sock.until("status")["running"]:
            pass
    assert ui.session._approver is None and ui.session._cancel is None


def test_delete_says_when_old_versions_stay(tmp_path, monkeypatch):  # A321
    ui = session_ui(tmp_path, timeout=0.3)
    with ui.connect() as sock:
        task_id = stopped_task(ui, sock)
        (ui.env.data / "undo" / task_id).mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(undo, "forget", lambda *_: False)
        sock.send({"type": "delete_task", "task_id": task_id})
        text = sock.until("notice")["text"]
        assert "COULD NOT delete the kept old versions" in text
        assert f"ghost forget {task_id}" in text  # A328: `ghost tasks` only lists


def test_only_run_now_says_the_owner_asked(tmp_path):  # A325
    ui = session_ui(tmp_path)
    put(ui)
    with ui.connect() as sock:
        (s,) = saved_schedules(ui)
        ui.llm.script = listing(ui)
        sock.send({"type": "schedule_run", "id": s.id})
        sock.until("result")
        sock.until("status")
    assert sock.of("started")[0]["kind"] == "run_now"
