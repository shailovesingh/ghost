"""A whole task through the UI's WebSocket with the fake model: steps, the approval card, the
answer, the result; and everything that can go wrong around an approval (decision D47, D48)."""

import json
import threading
import time

import pytest
from fake_llm import FakeLLM, call, finish, reply
from ui_support import make_ui, ready_to_undo, wait_until_idle

from ghost.agent.record import TaskResult, format_report
from ghost.api.messages import Answer, Start, parse_from_page
from ghost.security.approval import make_request
from ghost.tools.base import RiskTier

pytestmark = pytest.mark.usefixtures("loopback")


def move_task(tmp_path, *, then_finish=True, timeout=120.0):
    """A model that moves a.txt to b.txt (asked), then finishes citing the move."""
    ui = make_ui(tmp_path, FakeLLM(), timeout=timeout)
    (ui.env.root / "a.txt").write_text("hello")
    src, dst = str(ui.env.root / "a.txt"), str(ui.env.root / "b.txt")
    script = [reply(call("fs__move", {"src": src, "dst": dst}))]
    if then_finish:
        script.append(reply(finish("done", "moved it", [1])))
    ui.llm.script = script
    return ui


def start_and_wait_for_the_question(sock, task="move a.txt to b.txt"):
    if not sock.of("status"):
        sock.until("status")
    sock.send({"type": "start", "task": task})
    return sock.until("approval")


def audit(ui):
    return ui.env.rows()


# --- the happy path ---------------------------------------------------------------------------


def test_a_task_runs_end_to_end_with_an_approval(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        # what the page is shown is what the console would show
        assert approval["tool"] == "fs.move" and approval["risk"] == "R2"
        assert approval["operations"] == 1 and approval["seconds_left"] in (119, 120)
        assert approval["source"] == "the AI agent"
        assert any("a.txt" in line and "b.txt" in line for line in approval["lines"])
        assert (ui.env.root / "a.txt").exists()  # nothing moved before the answer
        sock.send(
            {
                "type": "answer",
                "id": approval["id"],
                "ops_hash": approval["ops_hash"],
                "approve": True,
            }
        )
        closed = sock.until("approval_closed")
        result = sock.until("result")
        last = sock.until("status")

    assert closed == {"type": "approval_closed", "id": approval["id"], "reason": "approved"}
    assert result["outcome"] == "done" and result["exit_code"] == 0 and not result["resumable"]
    assert result["report"].startswith("\nResult: DONE") and "[1] fs.move" in result["report"]
    assert "ok (verified), audit #1" in result["report"]
    assert (
        result["actions"][0]["tool"] == "fs.move" and "verified" in result["actions"][0]["status"]
    )
    assert last["running"] is False
    # the steps are the lines `ghost do` prints
    steps = [m["line"] for m in sock.of("step")]
    assert any(line.startswith("[1] fs.move") for line in steps)
    assert any("ok (verified)" in line for line in steps)
    # the answer was really a person's: the file moved and the audit says approved, by the agent
    assert not (ui.env.root / "a.txt").exists() and (ui.env.root / "b.txt").read_text() == "hello"
    (row,) = audit(ui)
    assert (row["caller"], row["tool"], row["status"], row["approved"]) == (
        "agent",
        "fs.move",
        "ok",
        1,
    )
    assert row["ops_hash"] == approval["ops_hash"]


def test_the_report_is_the_text_ghost_do_prints(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        answer(sock, approval)
        result = sock.until("result")
    (task_result,) = ui.results
    assert result["report"] == format_report(task_result)
    assert "The model's summary (its own claim, not checked by Ghost):" in result["report"]
    assert "  | moved it" in result["report"]
    assert "Ghost's record of what happened:" in result["report"]


def test_a_denial_moves_nothing_and_is_audited(tmp_path):
    ui = move_task(tmp_path, then_finish=False)
    ui.llm.script.append(reply(finish("failed", "you said no")))
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        sock.send(
            {
                "type": "answer",
                "id": approval["id"],
                "ops_hash": approval["ops_hash"],
                "approve": False,
            }
        )
        closed = sock.until("approval_closed")
        result = sock.until("result")
    assert closed["reason"] == "denied"
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    (row,) = audit(ui)
    assert row["status"] == "denied" and row["approved"] == 0
    assert "denied by you" in result["report"] and result["outcome"] == "failed"


# --- answers that must not count ---------------------------------------------------------------


def answer(sock, approval, **changes):
    msg = {
        "type": "answer",
        "id": approval["id"],
        "ops_hash": approval["ops_hash"],
        "approve": True,
    }
    sock.send(msg | changes)


def test_a_wrong_hash_never_approves_and_ends_the_question_as_a_denial(tmp_path):
    ui = move_task(tmp_path, then_finish=False)
    ui.llm.script.append(reply(finish("failed", "denied")))
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        answer(sock, approval, ops_hash="0" * 64)
        assert sock.until("approval_closed")["reason"] == "denied"
        sock.until("result")
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    (row,) = audit(ui)
    assert row["status"] == "denied" and not row["approved"]


def test_an_answer_for_another_question_is_ignored_and_the_real_one_still_works(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        answer(sock, approval, id="deadbeefdeadbeef")  # a stale click
        assert (ui.env.root / "a.txt").exists()
        answer(sock, approval)  # the real answer
        assert sock.until("approval_closed")["reason"] == "approved"
        assert sock.until("result")["outcome"] == "done"
    assert (ui.env.root / "b.txt").exists()


def test_a_second_answer_and_an_answer_with_nothing_open_do_nothing(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        sock.until("status")
        sock.send({"type": "answer", "id": "x", "ops_hash": "y", "approve": True})  # nothing open
        approval = start_and_wait_for_the_question(sock)
        answer(sock, approval)
        answer(sock, approval, approve=False)  # a second one, which would have been a "no"
        result = sock.until("result")
        sock.until("status")
        answer(sock, approval)  # after the task has ended
        sock.send({"type": "stop"})
    assert result["outcome"] == "done"
    assert (ui.env.root / "b.txt").exists() and len(audit(ui)) == 1


def test_no_answer_is_a_deny_that_says_nobody_answered(tmp_path):
    ui = move_task(tmp_path, timeout=0.4)
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        assert approval["seconds_left"] == 0  # 0.4 s, rounded
        closed = sock.until("approval_closed")
        result = sock.until("result")
        answer(sock, approval)  # too late
    assert closed["reason"] == "timed out"
    assert result["outcome"] == "stopped" and result["exit_code"] == 3 and result["resumable"]
    assert "nobody answered" in result["report"]
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    (row,) = audit(ui)
    assert row["status"] == "denied" and not row["approved"]


def test_stop_during_a_question_cancels_it_and_the_task(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        start_and_wait_for_the_question(sock)
        began = time.monotonic()
        sock.send({"type": "stop"})
        closed = sock.until("approval_closed")
        result = sock.until("result")
        took = time.monotonic() - began
    assert closed["reason"] == "cancelled" and took < 3
    assert result["outcome"] == "cancelled" and result["exit_code"] == 130
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    assert [r["status"] for r in audit(ui)] == ["denied"]


# --- one task at a time -------------------------------------------------------------------------


def test_start_while_a_task_runs_is_refused_and_nothing_else_starts(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        approval = start_and_wait_for_the_question(sock)
        sock.send({"type": "start", "task": "something else"})
        notice = sock.until("notice")
        assert notice["text"] == "A task is already running."
        answer(sock, approval, approve=False)
        sock.until("result")
        sock.until("status")
    assert ui.launched == ["move a.txt to b.txt"]


def test_a_new_task_can_start_after_the_last_one_and_gets_a_fresh_stop(tmp_path):
    ui = move_task(tmp_path)
    ui.llm.script = [reply(finish("done", "one")), reply(finish("done", "two"))]
    with ui.connect() as sock:
        sock.until("status")
        for expected in ("one", "two"):
            sock.send({"type": "start", "task": f"task {expected}"})
            result = sock.until("result")
            assert expected in result["report"] and result["outcome"] == "done"
            assert sock.until("status")["running"] is False
        # a Stop while idle does nothing and does not poison the next task
        sock.send({"type": "stop"})
    assert ui.launched == ["task one", "task two"]


def test_stop_then_a_new_task_is_not_cancelled_from_the_start(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        start_and_wait_for_the_question(sock)
        sock.send({"type": "stop"})
        assert sock.until("result")["outcome"] == "cancelled"
        sock.until("status")
        ui.llm.script = [reply(finish("done", "fine"))]
        sock.send({"type": "start", "task": "next"})
        assert sock.until("result")["outcome"] == "done"


def test_a_task_that_cannot_start_says_so_and_the_page_can_try_again(tmp_path):
    outcomes = [None, RuntimeError("boom")]

    def launch(task, cancel, approver, out):
        out.write("one line\n")
        item = outcomes.pop(0) if outcomes else TaskResult(status="done", summary="ok")
        if isinstance(item, Exception):
            raise item
        return item

    ui = make_ui(tmp_path, launch=launch)
    with ui.connect() as sock:
        sock.until("status")
        for _ in range(2):  # returns None, then raises
            sock.send({"type": "start", "task": "x"})
            assert "could not run" in sock.until("notice")["text"]
            assert sock.until("status")["running"] is False
        sock.send({"type": "start", "task": "x"})
        assert sock.until("result")["outcome"] == "done"
    assert [m["line"] for m in sock.of("step")] == ["one line"] * 3


# --- pages ----------------------------------------------------------------------------------


def test_a_new_page_gets_the_open_question_and_the_old_page_cannot_answer_it(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as first:
        approval = start_and_wait_for_the_question(first)
        old_page = ui.session.page
        with ui.connect() as second:
            second.until("status")
            again = second.until("approval")
            assert again["id"] == approval["id"] and again["ops_hash"] == approval["ops_hash"]
            assert again["seconds_left"] in (118, 119, 120)
            # the old page was told and closed; whatever it sends now is not heard
            assert ui.session.page is not old_page
            ui.session.handle(
                old_page,
                Answer(type="answer", id=again["id"], ops_hash=again["ops_hash"], approve=True),
            )
            time.sleep(0.3)
            assert (ui.env.root / "a.txt").exists() and ui.session.running
            answer(second, again)
            assert second.until("result")["outcome"] == "done"
    assert (ui.env.root / "b.txt").exists()


def test_a_page_that_leaves_does_not_stop_the_task_but_nobody_can_answer(tmp_path):
    ui = move_task(tmp_path, timeout=0.5)
    with ui.connect() as sock:
        start_and_wait_for_the_question(sock)
    # the page is gone; the question times out as a deny
    wait_until_idle(ui.session)
    assert (ui.env.root / "a.txt").exists() and not (ui.env.root / "b.txt").exists()
    assert [r["status"] for r in audit(ui)] == ["denied"]


def test_a_closed_connection_while_idle_leaves_no_page(tmp_path):
    ui = make_ui(tmp_path, launch=lambda *a: None)
    with ui.connect() as sock:
        sock.until("status")
    time.sleep(0.2)
    assert ui.session.page is None


# --- untrusted text ------------------------------------------------------------------------------


def test_control_and_bidi_characters_arrive_escaped_in_steps_and_in_the_card(tmp_path):
    evil = "evil\x1b[2J\u202egnp.txt\r\nfake line"

    def launch(task, cancel, approver, out):
        out.write(evil + "\n")
        approver.ask(make_request(evil, RiskTier.R2, [f"move {evil} -> {evil}"], source=evil))
        return TaskResult(status="done", summary=evil)

    ui = make_ui(tmp_path, launch=launch)
    with ui.connect() as sock:
        sock.until("status")
        sock.send({"type": "start", "task": "x"})
        approval = sock.until("approval")
        answer(sock, approval, approve=False)
        result = sock.until("result")

    def clean(text: str) -> bool:
        return all(c.isprintable() or c == "\n" for c in text)

    steps = [m["line"] for m in sock.of("step")]
    assert all(clean(line) and "\n" not in line for line in steps)
    assert any("\\x1b" in line and "\\u202e" in line for line in steps)
    for field in (approval["tool"], approval["source"], *approval["lines"]):
        assert clean(field) and "\\x1b" in field and "\\u202e" in field
    assert clean(result["report"].replace("\n", " "))
    assert "\x1b" not in result["report"] and "\u202e" not in result["report"]


def test_a_start_message_object_is_what_the_server_checks():
    # the page's own text limits are the server's: 1 to 2,000 characters, not blank
    assert Start(type="start", task="x" * 2000).task
    for bad in ("", "  \n\t"):
        with pytest.raises(ValueError):
            Start(type="start", task=bad)


def test_shutdown_stops_the_task_and_waits_for_it(tmp_path):
    ui = move_task(tmp_path)
    with ui.connect() as sock:
        start_and_wait_for_the_question(sock)
        began = time.monotonic()
        ui.session.shutdown(5)  # what Ctrl+C in the console does
        assert time.monotonic() - began < 3 and not ui.session.running
        assert sock.until("approval_closed")["reason"] == "cancelled"
        assert sock.until("result")["outcome"] == "cancelled"
    assert (ui.env.root / "a.txt").exists()


# --- a page that connects while the task changes (A124) ----------------------------------------


class FakePage:
    """What `UiSession` needs of a page: `send` and `close`. It keeps what it was sent."""

    def __init__(self) -> None:
        self.got: list = []

    def send(self, msg) -> None:
        self.got.append(msg)

    def close(self, code: int) -> None:
        pass

    def kinds(self) -> list[str]:
        return [m.type for m in self.got]


def _slow(fn, then):
    """`fn`, with `then()` started right after it has returned and 0.6 s for it to take effect."""

    done = []

    def wrapper(*a, **kw):
        out = fn(*a, **kw)
        if done:  # only the first call
            return out
        done.append(1)
        then()
        time.sleep(0.6)  # long enough for the task thread (it looks every 0.1 s) to react
        return out

    return wrapper


def test_a_page_that_connects_as_the_question_closes_is_not_left_with_a_dead_card(tmp_path):
    asked = threading.Event()
    release = threading.Event()

    def launch(task, cancel, approver, out):
        asked.set()
        approver.ask(make_request("fs__move", RiskTier.R2, ["move a to b"], "agent"))
        release.set()
        return None

    ui = make_ui(tmp_path, launch=launch)
    first, second = FakePage(), FakePage()
    session = ui.session
    session.attach(first)
    session.handle(first, Start(type="start", task="x"))
    assert asked.wait(5)
    approver = session._approver
    while approver.current() is None:
        time.sleep(0.01)
    request, request_id, _ = approver.current()
    # the question is answered right after the new page's attach has looked at it
    approver.current = _slow(
        approver.current,
        lambda: threading.Thread(
            target=approver.answer, args=(request_id, request.ops_hash, True), daemon=True
        ).start(),
    )
    session.attach(second)
    assert release.wait(5)
    wait_until_idle(session)
    kinds = second.kinds()
    # the card is shown, then closed; never closed first and shown after (a card nobody can answer)
    assert kinds.index("approval") < kinds.index("approval_closed")
    assert kinds[kinds.index("approval_closed") :].count("approval") == 0


def test_a_page_that_connects_as_the_task_ends_does_not_see_running_forever(tmp_path):
    go = threading.Event()

    def launch(task, cancel, approver, out):
        go.wait(10)
        return None

    ui = make_ui(tmp_path, launch=launch)
    first, second = FakePage(), FakePage()
    session = ui.session
    session.attach(first)
    session.handle(first, Start(type="start", task="x"))
    while not session.running:
        time.sleep(0.01)
    # the task ends right after the new page's status has been made (it says "running")
    session.status = _slow(session.status, go.set)
    session.attach(second)
    wait_until_idle(session)
    with session._lock:  # the end of the task has said everything it has to say
        pass
    statuses = [m.running for m in second.got if m.type == "status"]
    assert statuses[-1] is False, statuses


# --- undo from the page (D82) -----------------------------------------------------------------


def test_the_page_can_take_back_a_task_after_its_own_yes(tmp_path):
    ui = move_task(tmp_path)
    ready_to_undo(ui.session, ui.env)
    a, b = ui.env.root / "a.txt", ui.env.root / "b.txt"
    with ui.connect() as sock:
        sock.send(answer_of(start_and_wait_for_the_question(sock), True))
        result = sock.until("result")
        assert result["changed"] and b.exists()
        wait_until_idle(ui.session)

        sock.send({"type": "undo", "task_id": result["task_id"]})
        question = sock.until("approval")
        assert question["tool"] == "undo.apply" and question["source"] == ""
        assert f"move {b} -> {a}" in question["lines"]
        sock.send({"type": "start", "task": "another"})  # not while it is asked
        assert "running" in sock.until("notice")["text"]
        sock.send(answer_of(question, False))
        refused = sock.until("undone")
        assert not refused["ok"] and refused["changed"] and b.exists()
        wait_until_idle(ui.session)

        sock.send({"type": "undo", "task_id": result["task_id"]})
        sock.send(answer_of(sock.until("approval"), True))
        done = sock.until("undone")
        assert done["ok"] and not done["changed"] and a.exists() and not b.exists()
        wait_until_idle(ui.session)

        ui.llm.script.append(reply(finish("done", "noted")))  # A299: a reply knows of the undo
        sock.send({"type": "start", "task": "and now?", "follow_up": True})
        sock.until("result")
        assert "the owner took back 1 change(s) of this task" in str(ui.llm.seen[-1])
    assert [r["caller"] for r in audit(ui) if r["tool"] == "undo.apply"] == ["ui", "ui"]


def answer_of(approval, approve):
    return {
        "type": "answer",
        "id": approval["id"],
        "ops_hash": approval["ops_hash"],
        "approve": approve,
    }


@pytest.mark.parametrize("task_id", ["cli", "..", "AB12CD34", 12345678])
def test_an_undo_message_that_is_not_a_task_id_closes_the_connection(tmp_path, task_id):
    with pytest.raises(ValueError):
        parse_from_page(json.dumps({"type": "undo", "task_id": task_id}))
