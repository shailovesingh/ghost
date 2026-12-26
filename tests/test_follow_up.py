"""Follow-up chat in `ghost ui` (D68): what a reply is told, what it is not given, and the
private-data mark that goes with it. Fake model, fake search."""

import contextlib
import io
import json
import sqlite3
import threading
from contextlib import closing
from functools import partial

import httpx2
import pytest
from box_support import ScriptedBox, resume_boxed, run_boxed
from conftest import make_env
from fake_llm import FakeLLM, api_error, call, finish, reply
from fake_search import FakeSearch
from pydantic import ValidationError
from ui_support import make_launch, make_ui, wait_until_idle

from ghost.__main__ import main
from ghost.agent.ending import FOLLOW_UP_NOT_KEPT, SUMMARY_NOT_KEPT
from ghost.agent.graph import resume_task, run_task
from ghost.agent.host import resume_task_boxed, run_task_boxed
from ghost.agent.messages import (
    EARLIER_CHARS,
    EARLIER_HEADER,
    History,
    assistant_message,
    estimate_tokens,
)
from ghost.agent.record import LIMITS, ActionRecord, TaskResult, shown_args
from ghost.agent.store import TaskStore
from ghost.api.messages import FolderAdd, FolderConfirm, parse_from_page, summarize
from ghost.api.session import (
    MAX_TURNS,
    UiSession,
    earlier_record,
    note_undone,
    turn_text,
)
from ghost.config import Settings
from ghost.executor import Executor
from ghost.llm import LLM, LLMError
from ghost.memory import MemoryStore
from ghost.storage import ARGS_CAP, AuditLog
from ghost.tools import default_registry
from ghost.tools.base import CancelToken, Observation

KEY = "made-up-search-key-0123456789"  # not the shape of a key: only its value can hide it


def done(summary="ok"):
    return reply(finish("done", summary))


def run(ui, sock, task, *, follow_up, approve=True):
    """One task through the page; answers every question the same way."""
    sock.send({"type": "start", "task": task, "follow_up": follow_up})
    while True:
        msg = sock.next()
        if msg["type"] == "approval":
            sock.send(
                {
                    "type": "answer",
                    "id": msg["id"],
                    "ops_hash": msg["ops_hash"],
                    "approve": approve,
                }
            )
        elif msg["type"] == "result":
            sock.until("status")
            return msg


def said(llm, request: int) -> list[str]:
    """The user messages of one model request."""
    return [m["content"] for m in llm.seen[request] if m["role"] == "user"]


# --- the page ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [{"earlier": "x"}, {"private": False}, {"follow_up": "yes"}, {"follow_up": 1}],
)
def test_the_page_can_send_only_the_flag(extra):
    import json

    with pytest.raises(ValidationError):
        parse_from_page(json.dumps({"type": "start", "task": "t", **extra}))
    assert parse_from_page('{"type":"start","task":"t"}').follow_up is False


@pytest.mark.usefixtures("loopback")
def test_a_reply_is_told_about_the_task_before_and_new_chat_clears_it(tmp_path):
    ui = make_ui(tmp_path, FakeLLM(done("Wrote about agents."), done(), done(), done()))
    with ui.connect() as sock:
        sock.until("status")
        first = run(ui, sock, "write about agents", follow_up=True)  # nothing before: no record
        run(ui, sock, "make it shorter", follow_up=True)
        run(ui, sock, "something else", follow_up=False)
        run(ui, sock, "and again", follow_up=True)
    assert first["private"] is False
    assert said(ui.llm, 0) == ["write about agents"]
    record, task = said(ui.llm, 1)
    assert task == "make it shorter" and record.startswith(EARLIER_HEADER)
    assert "request: write about agents" in record and "answer: Wrote about agents." in record
    assert said(ui.llm, 2) == ["something else"]  # new chat
    record, _ = said(ui.llm, 3)
    assert "something else" in record and "agents" not in record


@pytest.mark.usefixtures("loopback")
def test_a_reply_is_told_about_at_most_five_tasks(tmp_path):
    ui = make_ui(tmp_path, FakeLLM(*[done() for _ in range(7)]))
    with ui.connect() as sock:
        sock.until("status")
        for i in range(7):
            run(ui, sock, f"request number {i}", follow_up=True)
    record, _ = said(ui.llm, 6)
    assert [i for i in range(7) if f"request number {i}" in record] == [1, 2, 3, 4, 5]
    assert record.index("number 5") < record.index("number 1")  # newest first
    assert len(ui.session._turns) == MAX_TURNS


@pytest.mark.usefixtures("loopback")
def test_ghosts_action_lines_are_in_the_record_without_the_written_text(tmp_path):
    ui = make_ui(tmp_path, FakeLLM())
    path = str(ui.env.root / "doc.md")
    ui.llm.script = [
        reply(call("fs__write_text", {"path": path, "text": "SECRET DRAFT"})),
        done("saved"),
        done(),
    ]
    with ui.connect() as sock:
        sock.until("status")
        run(ui, sock, "write a doc", follow_up=False)
        run(ui, sock, "make it shorter", follow_up=True)
    record, _ = said(ui.llm, 2)
    assert "ran: fs.write_text" in record and "doc.md" in record and "-> ok" in record
    assert "SECRET DRAFT" not in record


def test_the_record_is_cut_to_its_size_with_the_newest_kept():
    turns = [f"- request: turn {i} " + "x" * 700 for i in range(5)]
    text = earlier_record(turns)
    assert len(text) <= EARLIER_CHARS and text.startswith(EARLIER_HEADER)
    assert [i for i in range(5) if f"turn {i} " in text] == [2, 3, 4]
    huge = earlier_record(["old", "- request: new " + "y" * 9000])
    assert len(huge) == EARLIER_CHARS and "request: new" in huge and "old" not in huge


def test_the_note_about_an_undo_is_not_cut_off():
    """A303: a long turn loses its end, never that the owner took changes back."""
    turn = "- request: write them\n  ended: done\n" + "  answer: " + "z" * 9000
    record = earlier_record([note_undone(turn, 12)])
    assert "took back 12 change(s)" in record and record.index("request") < record.index("took")


def test_the_earlier_record_is_cut_first_when_the_request_is_too_large():
    earlier = earlier_record(["- request: " + "e" * 2000])
    history = History.start("system", "the task", earlier)
    history.add(assistant_message("", [("c", "fs__read_text", "{}")]))
    result = Observation(ok=True, tool="fs.read_text", status="ok", data={"text": "r" * 3000})
    history.answer_observation("c", "fs__read_text", result)
    budget = estimate_tokens(history.messages, []) - 200
    assert history.fit([], budget)
    assert len(history.messages[1]["content"]) < len(earlier) - 600
    assert history.messages[1]["content"].startswith(EARLIER_HEADER)
    assert "r" * 3000 in history.messages[-1]["content"]  # the result was not touched
    assert history.messages[2]["content"] == "the task"
    history.fit([], 100)  # much too large: the whole record goes
    assert "eee" not in history.messages[1]["content"]


def test_a_task_that_starts_like_the_header_is_not_cut():
    task = EARLIER_HEADER + " " + "t" * 2000
    history = History.start("system", task)
    history.add(assistant_message("hello", []))
    assert not history.fit([], 100) and history.messages[1]["content"] == task


# --- what a reply is not given -----------------------------------------------------------------


@pytest.mark.usefixtures("loopback")
def test_no_approval_is_carried_over_to_a_reply(tmp_path):
    fake = FakeSearch()
    env = make_env(tmp_path, desktop_apps=(), settings_kw={"tavily_api_key": KEY})
    llm = FakeLLM(
        reply(call("web__search", {"query": "one"})),
        done(),
        reply(call("web__search", {"query": "two"})),
        done(),
    )
    (tmp_path / "ui").mkdir()
    ui = make_ui(tmp_path / "ui", llm)
    ui.session._launch = make_launch(env, llm, [], [], search=fake)
    with ui.connect() as sock:
        sock.until("status")
        run(ui, sock, "research", follow_up=False)
        run(ui, sock, "more", follow_up=True)
    assert fake.queries == ["one", "two"]
    assert [m["tool"] for m in sock.of("approval")] == ["web.search", "web.search"]


@pytest.mark.usefixtures("loopback")
def test_the_private_mark_goes_through_several_replies_until_new_chat(tmp_path):
    fake = FakeSearch()
    ui = make_ui(tmp_path, FakeLLM())
    ui.session._launch = make_launch(ui.env, ui.llm, [], ui.results, search=fake)
    (ui.env.root / "notes.txt").write_text("private words")
    search = reply(call("web__search", {"query": "topic"}))
    ui.llm.script = [
        reply(call("fs__read_text", {"path": str(ui.env.root / "notes.txt")})),
        done("the notes say: private words"),
        search,
        done(),
        search,
        done(),
        search,
        done(),
    ]
    with ui.connect() as sock:
        sock.until("status")
        assert run(ui, sock, "read my notes", follow_up=False)["private"] is True
        for n in (1, 2):
            assert run(ui, sock, f"search {n}", follow_up=True)["private"] is True
        assert fake.queries == []
        assert [r.actions[0].denied_by for r in ui.results[1:]] == ["policy", "policy"]
        assert run(ui, sock, "search again", follow_up=False)["private"] is False
    assert fake.queries == ["topic"]

    history = ui.session  # the history holds the reply only, and no summary for a reply
    wait_until_idle(history)
    from ghost.memory import MemoryStore

    entries = MemoryStore(ui.env.data).history(10)[0]
    by_task = {e.task: e for e in entries}
    assert set(by_task) == {"read my notes", "search 1", "search 2", "search again"}
    assert by_task["search 1"].summary == by_task["search 2"].summary == FOLLOW_UP_NOT_KEPT
    # its own search is content too (A130), so this summary is not kept either
    assert by_task["search again"].summary == SUMMARY_NOT_KEPT
    assert "private words" not in " ".join(e.task + e.summary for e in entries)


def test_ghost_ui_hands_the_record_and_the_mark_to_the_task(tmp_path, monkeypatch):
    """The real `launch` of `ghost ui`, with `serve` and the run stubbed out."""
    got = {}
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", f'["{tmp_path.as_posix()}"]')
    monkeypatch.setenv("GROQ_API_KEY", "gsk_madeUpKey0123456789")
    monkeypatch.setattr("ghost.api.server.serve", lambda s, launch, **kw: got.update(l=launch) or 0)
    monkeypatch.setattr("ghost.agent.graph.run_task", lambda *a, **kw: got.update(kw=kw))
    assert main(["ui", "--no-browser"]) == 0
    from ghost.tools.base import CancelToken

    got["l"]("t", CancelToken(), None, io.StringIO(), earlier="record", private=True)
    assert got["kw"]["earlier"] == "record" and got["kw"]["private"] is True


# --- the mark across a resume -------------------------------------------------------------------


def test_an_index_made_before_9b_gets_the_new_columns(tmp_path):
    (tmp_path / "tasks").mkdir()
    with sqlite3.connect(tmp_path / "tasks" / "index.db") as conn:
        conn.execute(
            "CREATE TABLE ghost_tasks (task_id TEXT PRIMARY KEY, created TEXT NOT NULL, "
            "updated TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', task TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO ghost_tasks VALUES ('0a0b0c0d', 'c', 'u', 't', 'resumable', '', 'x')"
        )
    store = TaskStore(tmp_path)
    row = store.get("0a0b0c0d")
    assert (row.task, row.private, row.follow_up) == ("x", False, False)
    store.register("11223344", "reply", private=True, follow_up=True)
    assert (store.get("11223344").private, store.get("11223344").follow_up) == (True, True)
    assert TaskStore(tmp_path).get("11223344").private  # opened again: nothing is reset


@pytest.mark.parametrize("claim", [False, True])
def test_a_box_that_says_the_mark_is_clear_does_not_clear_it(tmp_path, claim):
    """A compromised box: on the resume of a follow-up it says nothing private was read, and
    tries to search. The host's own `index.db` decides."""
    fake = FakeSearch()
    env = make_env(tmp_path, desktop_apps=(), search=fake,
                   agent_tools=frozenset({"web.search"}))  # fmt: skip
    store = TaskStore(env.data)
    store.register("0a0b0c0d", "reply", private=True, follow_up=True)
    seen = {}

    def script(c):
        c.call("begin", resumed=True, private_read=claim)
        seen["search"] = c.prepare("web.search", {"query": "leak"}, 1)
        seen["again"] = c.call("begin", resumed=True, private_read=False)
        c.finish("failed", "x")

    result = resume_task_boxed(
        lambda t: ScriptedBox(script), "0a0b0c0d", FakeLLM(), env.executor, env.registry, store,
        LIMITS, out=io.StringIO(),
    )  # fmt: skip
    assert seen["search"]["final"]["status"] == "denied" and fake.queries == []
    assert seen["again"]["error"]["kind"] == "refused"
    assert result.private is True


def test_the_box_is_told_the_record_and_never_a_key(tmp_path):
    env = make_env(tmp_path, desktop_apps=(), settings_kw={"tavily_api_key": "made-up-key-42"},
                   search=FakeSearch(), agent_tools=frozenset({"web.search"}))  # fmt: skip
    seen = {}

    def script(c):
        seen["hello"] = c.hello
        seen["facts"] = c.begin()
        c.finish("failed", "x")

    result = run_task_boxed(
        lambda t: ScriptedBox(script), "a reply", FakeLLM(), env.executor, env.registry,
        out=io.StringIO(), earlier="the record", private=True,
    )  # fmt: skip
    assert seen["hello"]["earlier"] == "the record" and seen["hello"]["task"] == "a reply"
    assert seen["facts"]["web_search"] is True and seen["facts"]["private_read"] is True
    assert "made-up-key-42" not in str(seen)
    assert isinstance(result, TaskResult) and result.private


# --- A192: a reply learns which files were written -----------------------------------------------


def _act(n, tool, args, status="ok"):
    return ActionRecord(n=n, tool=tool, args=shown_args(tool, args), status=status)


@pytest.mark.parametrize("text_first", [False, True])
def test_a_written_file_is_named_however_long_its_path_and_however_late(text_first):
    path = "C:\\Users\\me\\" + "a very long folder name\\" * 9 + "document.md"
    assert len(path) > 220
    written = {"path": path, "text": "SECRET " * 2000}
    if text_first:
        written = {"text": written["text"], "path": path}
    actions = [_act(n, "fs.list_dir", json.dumps({"path": "C:\\x" * 30})) for n in range(1, 12)]
    actions.append(_act(12, "fs.write_text", json.dumps(written)))
    result = TaskResult(status="done", summary="s" * 3000, actions=actions, reason="r" * 500)
    record = earlier_record([turn_text(default_registry(), "w" * 900, result)])
    assert len(record) <= EARLIER_CHARS
    assert json.dumps(path) in record and "SECRET" not in record


def test_a_long_path_stays_whole_when_the_audit_log_cut_the_text():
    """A box's report is built from `args_json`, which the audit log cuts (`ARGS_CAP`)."""
    path = "C:\\" + "d" * 300 + ".md"
    cut = json.dumps({"path": path, "text": "x" * 9000})[:ARGS_CAP]
    assert json.dumps(path) in shown_args("fs.overwrite_text", cut)


# --- A193: the mark and the summary rule of a boxed task ------------------------------------------


def test_a_boxed_task_that_read_a_file_hands_the_mark_to_its_reply(tmp_path):
    env = make_env(tmp_path, desktop_apps=(), agent_tools=frozenset({"fs.read_text"}))
    (env.root / "notes.txt").write_text("private words")

    def script(c):
        c.begin()
        token = c.prepare("fs.read_text", {"path": str(env.root / "notes.txt")}, 1)["token"]
        c.ask(token)
        c.commit(token)
        c.finish("done", "read")

    result = run_task_boxed(
        lambda t: ScriptedBox(script), "read my notes", FakeLLM(), env.executor, env.registry,
        out=io.StringIO(),
    )  # fmt: skip
    assert env.approver.requests and result.private is True


def _summaries(env) -> list[str]:
    return [e.summary for e in MemoryStore(env.data).history(10)[0]]


def test_a_boxed_reply_keeps_no_summary(tmp_path):
    env = make_env(tmp_path, desktop_apps=())
    run_boxed(env, FakeLLM(done("S")), earlier="the record")
    assert _summaries(env) == [FOLLOW_UP_NOT_KEPT]


@pytest.mark.parametrize("boxed", [True, False])
def test_a_resumed_reply_keeps_no_summary(tmp_path, boxed):
    env = make_env(tmp_path, desktop_apps=())
    store = TaskStore(env.data)
    start = run_boxed if boxed else partial(_run_here, out=io.StringIO())
    first = start(env, FakeLLM(api_error()), store=store, earlier="the record")
    assert first.resumable and _summaries(env) == []
    again = Executor(env.registry, env.settings, env.audit, env.approver, cancel=CancelToken())
    if boxed:
        resume_boxed(env, FakeLLM(done("S")), store, first.task_id, executor=again)
    else:
        resume_task(first.task_id, FakeLLM(done("S")), again, env.registry, store,
                    out=io.StringIO())  # fmt: skip
    assert _summaries(env) == [FOLLOW_UP_NOT_KEPT]


def _run_here(env, llm, **kw):
    return run_task("a reply", llm, env.executor, env.registry, **kw)


# --- A193: the other secret is redacted by the gateway and by the page's audit log ----------------


def test_the_search_key_is_not_quoted_in_a_provider_error():
    def refuse(request):
        return httpx2.Response(400, json={"error": {"message": f"bad request near {KEY}"}})

    settings = Settings(groq_api_key="gsk_unused0000000000", tavily_api_key=KEY)
    llm = LLM(settings, transport=httpx2.MockTransport(refuse))
    with pytest.raises(LLMError) as error:
        llm.chat([{"role": "user", "content": "hi"}], [])
    assert KEY not in str(error.value) and "bad request near" in str(error.value)


@pytest.mark.usefixtures("loopback")
def test_the_search_key_is_not_written_to_the_audit_log_by_the_page(tmp_path, monkeypatch):
    # a made-up profile: tmp_path is inside the real AppData, which may never be added
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    env = make_env(tmp_path, desktop_apps=(), settings_kw={"tavily_api_key": KEY})
    folder = tmp_path / KEY
    folder.mkdir()
    session = UiSession(
        summarize(env.settings), lambda *a, **kw: None, approval_timeout=1, settings=env.settings
    )
    session._folders(FolderAdd(type="folder_add", path=str(folder)))
    confirm = FolderConfirm(type="folder_confirm", id=session._pending[0])
    session._folders(confirm)
    rows = json.dumps(AuditLog(env.data / "ghost.db").latest())
    assert "folder" in rows and KEY not in rows


# --- A194: two Ghosts started together after the update ------------------------------------


def test_two_starts_at_once_both_add_the_columns(tmp_path, monkeypatch):
    (tmp_path / "tasks").mkdir()
    with closing(sqlite3.connect(tmp_path / "tasks" / "index.db")) as conn, conn:
        conn.execute(
            "CREATE TABLE ghost_tasks (task_id TEXT PRIMARY KEY, created TEXT NOT NULL, "
            "updated TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', task TEXT NOT NULL DEFAULT '')"
        )
    both = threading.Barrier(2)

    class Meet(sqlite3.Connection):
        def execute(self, sql, *args):
            found = super().execute(sql, *args)
            if sql.startswith("PRAGMA table_info"):
                rows = found.fetchall()
                with contextlib.suppress(threading.BrokenBarrierError):
                    both.wait(1)  # the other start has read the columns too, if it was let in
                return iter(rows)
            return found

    monkeypatch.setattr(
        TaskStore, "_connect", lambda self: sqlite3.connect(self.path, timeout=10, factory=Meet)
    )
    errors: list = []

    def start():
        try:
            TaskStore(tmp_path)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert errors == []
