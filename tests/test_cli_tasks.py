"""`ghost tasks`, `ghost resume` and `ghost forget` (plan section 5), with a scripted model."""

import re
import sqlite3

from conftest import make_env  # noqa: F401  (settings come from the environment here)
from fake_llm import FakeLLM, api_error, call, finish, reply
from test_cli import _configure

from ghost.__main__ import main


class _Model(FakeLLM):
    model = "fake/model"


def _use(monkeypatch, *script):
    llm = _Model(*script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    return llm


def _stopped_task(monkeypatch, tmp_path, capsys, configure=True):
    root = _configure(monkeypatch, tmp_path) if configure else None
    _use(monkeypatch, reply(call("sys__info", {})), api_error("connection", "boom"))
    assert main(["do", "look at the system please"]) == 1
    out = capsys.readouterr().out
    match = re.search(r"ghost resume ([0-9a-f]{8})", out)
    assert match, out
    return root, match.group(1)


def test_a_task_stopped_by_a_provider_problem_names_the_command_to_continue(
    monkeypatch, tmp_path, capsys
):
    _, task_id = _stopped_task(monkeypatch, tmp_path, capsys)
    assert main(["tasks"]) == 0
    listing = capsys.readouterr().out
    assert task_id in listing and "look at the system" in listing and "boom" in listing


def test_resume_continues_the_task_shows_the_record_and_deletes_it_when_done(
    monkeypatch, tmp_path, capsys
):
    _, task_id = _stopped_task(monkeypatch, tmp_path, capsys)
    _use(monkeypatch, reply(finish("done", "all good", [1])))
    assert main(["resume", task_id]) == 0
    captured = capsys.readouterr()
    assert "Result: DONE" in captured.out and "all good" in captured.out
    assert "Resuming task" in captured.out and "sys.info" in captured.out
    assert main(["tasks"]) == 0
    assert "No saved tasks" in capsys.readouterr().out


def test_resume_of_an_unknown_task_says_so_with_exit_code_2(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _use(monkeypatch)
    assert main(["resume", "deadbeef"]) == 2
    assert "no saved task" in capsys.readouterr().err


def test_resume_refuses_another_model(monkeypatch, tmp_path, capsys):
    _, task_id = _stopped_task(monkeypatch, tmp_path, capsys)
    llm = _use(monkeypatch)
    llm.model = "another/model"
    assert main(["resume", task_id]) == 2
    assert "approved for the first one" in capsys.readouterr().err
    assert main(["tasks"]) == 0 and task_id in capsys.readouterr().out  # still there


def test_forget_one_and_all(monkeypatch, tmp_path, capsys):
    _, first = _stopped_task(monkeypatch, tmp_path, capsys)
    _, second = _stopped_task(monkeypatch, tmp_path, capsys, configure=False)
    assert main(["forget", first]) == 0
    capsys.readouterr()
    assert main(["tasks"]) == 0
    listing = capsys.readouterr().out
    assert first not in listing and second in listing
    assert main(["forget"]) == 2  # names nothing
    assert main(["forget", "--all"]) == 0
    capsys.readouterr()
    assert main(["tasks"]) == 0 and "No saved tasks" in capsys.readouterr().out
    assert main(["forget", "deadbeef"]) == 1  # nothing to delete: say so
    assert "Not deleted" in capsys.readouterr().err


def test_forget_does_not_touch_a_task_that_is_running(monkeypatch, tmp_path, capsys):
    from ghost.agent.store import TaskStore

    _, task_id = _stopped_task(monkeypatch, tmp_path, capsys)
    held = TaskStore(tmp_path / "data").lock(task_id)  # another Ghost is running it
    try:
        assert main(["tasks"]) == 0 and task_id in capsys.readouterr().out
        assert main(["forget", task_id]) == 1
    finally:
        held.close()
    capsys.readouterr()
    assert main(["forget", task_id]) == 0


def test_old_tasks_are_forgotten_when_ghost_starts_a_task(monkeypatch, tmp_path, capsys):
    import sqlite3

    _, task_id = _stopped_task(monkeypatch, tmp_path, capsys)
    conn = sqlite3.connect(tmp_path / "data" / "tasks" / "index.db")
    conn.execute("UPDATE ghost_tasks SET updated = '2020-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()
    # not listed as a task, but said to be waiting: the text is still in the file (A91)
    assert main(["tasks"]) == 0
    out = capsys.readouterr().out
    assert "No saved tasks" not in out and f"ghost forget {task_id}" in out
    assert "older than 7 days" in out and "'do the thing'" not in out
    _use(monkeypatch, reply(finish("done", "x")))
    assert main(["do", "another task"]) == 0
    conn = sqlite3.connect(tmp_path / "data" / "tasks" / "index.db")
    assert conn.execute("SELECT count(*) FROM ghost_tasks").fetchone() == (0,)
    conn.close()
    assert not (tmp_path / "data" / "tasks" / task_id).exists()  # the whole folder is gone


def test_a_damaged_tasks_file_is_a_message_not_a_traceback(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    (tmp_path / "data" / "tasks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "tasks" / "index.db").write_bytes(b"this is not a database at all" * 20)
    _use(monkeypatch, reply(finish("done", "x")))
    for argv in (["tasks"], ["forget", "--all"], ["do", "x"], ["resume", "deadbeef"]):
        assert main(argv) == 2
        assert "is damaged" in capsys.readouterr().err


def test_a_tasks_file_in_use_is_not_called_damaged(monkeypatch, tmp_path, capsys):  # A200
    from ghost.agent.store import TaskStore

    _configure(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "data")
    monkeypatch.setattr(TaskStore, "_connect", lambda self: sqlite3.connect(self.path, timeout=0.1))
    holder = sqlite3.connect(store.path)
    try:
        holder.execute("BEGIN IMMEDIATE")  # another program is writing: opening needs no lock
        assert main(["tasks"]) == 0
        capsys.readouterr()
        holder.execute("ALTER TABLE ghost_tasks DROP COLUMN private")
        holder.commit()
        holder.execute("BEGIN IMMEDIATE")  # now the column must be added, and it cannot be
        assert main(["tasks"]) == 2
        err = capsys.readouterr().err
        assert "is in use" in err and "damaged" not in err and "Delete" not in err
    finally:
        holder.close()


def _forge_rows(tmp_path, *rows):
    import sqlite3

    from ghost.agent.store import TaskStore

    TaskStore(tmp_path / "data")  # creates the table
    conn = sqlite3.connect(tmp_path / "data" / "tasks" / "index.db")
    conn.executemany(
        "INSERT INTO ghost_tasks (task_id, created, updated, title, state) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_rows_with_ids_or_times_ghost_did_not_write_are_not_used_or_printed(
    monkeypatch, tmp_path, capsys
):
    """A90: tasks.db is not trusted, also its small table."""
    _configure(monkeypatch, tmp_path)
    _use(monkeypatch)
    hostile_id = "../../planted/evil"
    old = "2020-01-01T00:00:00+00:00"
    _forge_rows(
        tmp_path,
        (hostile_id, "x", "2026-12-20T00:00:00+00:00", "t", "running"),
        ("\x1b[2Jabcdef1", "x", "\x1b[31m2026", "t", "resumable"),
        ("../../old/evil", "x", old, "t", "resumable"),
        ("0123abcd", "x", "2099-12-20T\x1b[31m", "good id, bad time", "resumable"),
    )
    assert main(["tasks"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "evil" not in out and "0123abcd" in out
    assert main(["forget", "--all"]) == 0
    assert main(["forget", hostile_id, "\x1b[2J"]) == 1
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out + captured.err
    assert not (tmp_path / "planted").exists() and not (tmp_path.parent / "planted").exists()
    assert not list(tmp_path.rglob("evil*"))
    from ghost.agent.store import TaskStore

    assert TaskStore(tmp_path / "data").expired() == []  # invalid ids are never even expired
