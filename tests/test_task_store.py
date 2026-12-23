"""The saved-task store (Phase 8b, D59 as amended after A150): one folder per task, an index only
the host writes, a defensive open of the box-writable database, a delete that overwrites, and the
one-time split of the old shared files."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from ghost.agent import store as store_module
from ghost.agent.store import BoxStore, TaskStore, forget_tasks, shred_file, shred_tree

A, B = "aaaaaaaa", "bbbbbbbb"


def make_db(path, task_ids):
    """A `tasks.db` made by LangGraph's own saver, with a made-up checkpoint for each id."""
    conn = sqlite3.connect(path)
    SqliteSaver(conn).setup()
    for tid in task_ids:
        conn.execute(
            "INSERT INTO checkpoints VALUES (?, '', 'c1', NULL, 'json', ?, ?)",
            (tid, f"state of {tid}".encode(), b"{}"),
        )
        conn.execute(
            "INSERT INTO writes VALUES (?, '', 'c1', 't', '', 0, 'ch', 'json', ?)",
            (tid, f"write of {tid}".encode()),
        )
    conn.commit()
    return conn


def checkpoint_ids(path):
    with closing(sqlite3.connect(path)) as conn:
        return sorted(r[0] for r in conn.execute("SELECT thread_id FROM checkpoints"))


# --- a folder per task -------------------------------------------------------------------------


def test_each_task_has_its_own_folder_and_the_index_is_the_hosts_file(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "sort my pdfs " * 20)
    store.register(B, "other")
    assert store.task_dir(A) == tmp_path / "tasks" / A and store.task_dir(A).is_dir()
    assert store.path == tmp_path / "tasks" / "index.db"
    row = store.get(A)
    assert row.title == ("sort my pdfs " * 20)[:80]
    assert row.task == ("sort my pdfs " * 20)[:2000]
    assert sorted(r.task_id for r in store.all()) == [A, B]


@pytest.mark.parametrize("bad", ["", "..", "../x", "AAAAAAAA", "aaaaaaa", "aaaaaaaaa", "a/aaaaaa"])
def test_a_task_folder_is_only_ever_named_by_a_valid_id(tmp_path, bad):
    store = TaskStore(tmp_path)
    with pytest.raises(ValueError):
        store.task_dir(bad)
    assert forget_tasks(store, [bad]) == []


def test_the_box_store_opens_one_database_and_changes_nothing_else(tmp_path):
    folder = tmp_path / "tasks" / A
    folder.mkdir(parents=True)
    box = BoxStore(folder)
    box.register(A, "x")
    box.set_state(A, "resumable")
    box.remove(A)  # the host's jobs: nothing happens here
    with closing(box.connection(A)) as conn:
        conn.execute("CREATE TABLE t (x)")
    assert sorted(p.name for p in folder.iterdir()) == ["tasks.db"]


# --- the defensive open ------------------------------------------------------------------------


def test_a_database_with_a_trigger_or_a_view_is_refused(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    path = store.db_path(A)
    make_db(path, [A]).close()
    assert store.has_checkpoint(A)
    with closing(store.connection(A)):
        pass
    # what a compromised box could do: a trigger that makes a delete do nothing
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER keep BEFORE DELETE ON checkpoints BEGIN SELECT RAISE(IGNORE); END"
        )
    with pytest.raises(sqlite3.DatabaseError, match="trigger"):
        store.connection(A)
    assert not store.has_checkpoint(A)


def test_a_database_with_an_extra_table_or_a_view_is_refused(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    make_db(store.db_path(A), [A]).close()
    with closing(sqlite3.connect(store.db_path(A))) as conn, conn:
        conn.execute("CREATE TABLE stash (secret TEXT)")
    with pytest.raises(sqlite3.DatabaseError, match="stash"):
        store.connection(A)
    store.register(B, "y")
    make_db(store.db_path(B), [B]).close()
    with closing(sqlite3.connect(store.db_path(B))) as conn, conn:
        conn.execute("CREATE VIEW v AS SELECT * FROM checkpoints")
    with pytest.raises(sqlite3.DatabaseError, match="view"):
        store.connection(B)


def test_a_file_that_is_not_a_database_is_no_checkpoint(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    store.db_path(A).write_bytes(b"this is not a database at all" * 10)
    assert not store.has_checkpoint(A)
    with pytest.raises(sqlite3.DatabaseError):
        store.connection(A)


def test_the_hosts_connection_is_hardened(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    with closing(store.connection(A)) as conn:
        assert conn.execute("PRAGMA trusted_schema").fetchone() == (0,)
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        if hasattr(conn, "getconfig"):
            assert conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)


# --- forgetting --------------------------------------------------------------------------------


def test_forgetting_deletes_the_whole_folder_including_what_a_box_made(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    store.register(B, "keep me")
    make_db(store.db_path(A), [A]).close()
    (store.task_dir(A) / "tmp").mkdir()
    (store.task_dir(A) / "tmp" / "stash.txt").write_text("PRIVATE copy the box made")
    (store.task_dir(A) / "elsewhere.bin").write_bytes(b"x" * 100_000)
    make_db(store.db_path(B), [B]).close()
    assert forget_tasks(store, [A]) == [A]
    assert not store.task_dir(A).exists() and store.get(A) is None
    assert store.task_dir(B).is_dir() and store.has_checkpoint(B)  # the other task is untouched


def test_the_files_are_overwritten_before_they_are_unlinked(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    secret = b"PRIVATE-TEXT-9917 " * 500
    store.db_path(A).write_bytes(secret)
    (store.task_dir(A) / "tmp").mkdir()
    (store.task_dir(A) / "tmp" / "copy.txt").write_bytes(secret)
    seen = {}
    real = store_module.shred_file

    def spy(path, *, unlink=True):
        real(path, unlink=False)
        seen[path.name] = path.read_bytes()  # what is left on the disk when the unlink comes
        path.unlink()

    monkeypatch.setattr(store_module, "shred_file", spy)
    store.remove(A)
    assert set(seen) == {"tasks.db", "copy.txt"}
    assert all(set(v) == {0} and len(v) == len(secret) for v in seen.values())


def test_shred_file_zeroes_in_place_and_handles_read_only_and_empty_files(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"abc" * 10)
    os.chmod(f, 0o444)
    shred_file(f, unlink=False)
    assert f.read_bytes() == bytes(30)
    shred_file(f)
    assert not f.exists()
    empty = tmp_path / "e"
    empty.write_bytes(b"")
    shred_file(empty)
    assert not empty.exists()


def _link(target, link):
    """A directory link that needs no privilege: a junction on Windows, a symlink elsewhere."""
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       capture_output=True)  # fmt: skip
    else:
        os.symlink(target, link)


def test_a_link_in_a_task_folder_is_removed_and_never_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("do not touch")
    store = TaskStore(tmp_path)
    store.register(A, "x")
    _link(outside, store.task_dir(A) / "door")
    store.remove(A)
    assert not store.task_dir(A).exists()
    assert (outside / "precious.txt").read_text() == "do not touch"


def test_a_file_that_cannot_be_deleted_keeps_the_row_and_is_reported(tmp_path, monkeypatch):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    (store.task_dir(A) / "a.txt").write_text("1")
    (store.task_dir(A) / "b.txt").write_text("2")

    real = store_module.shred_file

    def locked(path, *, unlink=True):
        if path.name == "a.txt":
            raise PermissionError("in use")
        real(path, unlink=unlink)

    monkeypatch.setattr(store_module, "shred_file", locked)
    with pytest.raises(OSError):
        store.remove(A)
    assert store.get(A) is not None and not (store.task_dir(A) / "b.txt").exists()
    assert forget_tasks(store, [A]) == []  # told "not deleted", the owner can try again


def test_a_running_task_is_not_forgotten(tmp_path):
    store = TaskStore(tmp_path)
    store.register(A, "x")
    held = store.lock(A)
    try:
        assert forget_tasks(store, [A]) == [] and store.task_dir(A).is_dir()
    finally:
        held.close()
    assert forget_tasks(store, [A]) == [A]


# --- the old shared files, split once ----------------------------------------------------------


def old_index(conn, rows):
    conn.execute(
        "CREATE TABLE ghost_tasks (task_id TEXT PRIMARY KEY, created TEXT NOT NULL,"
        " updated TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,"
        " reason TEXT NOT NULL DEFAULT '')"
    )
    conn.executemany("INSERT INTO ghost_tasks VALUES (?, 't', 't', ?, 'resumable', 'why')", rows)
    conn.commit()


@pytest.mark.parametrize("where", ["data", "tasks"])
def test_an_old_shared_file_is_split_into_one_folder_per_task(tmp_path, where):
    """`data/tasks.db` (before 8b) and `data/tasks/tasks.db` (round 1) each held every task."""
    (tmp_path / "tasks").mkdir()
    old = tmp_path / "tasks.db" if where == "data" else tmp_path / "tasks" / "tasks.db"
    conn = make_db(old, [A, B, "cccccccc"])  # the third has no row in the index: an orphan
    old_index(conn, [(A, "first"), (B, "second")])
    conn.close()
    store = TaskStore(tmp_path)
    assert {r.task_id: r.title for r in store.all()} == {A: "first", B: "second"}
    assert store.get(A).reason == "why" and store.get(A).task == ""
    assert checkpoint_ids(store.db_path(A)) == [A] and checkpoint_ids(store.db_path(B)) == [B]
    with closing(sqlite3.connect(store.db_path(A))) as c:
        assert c.execute("SELECT count(*) FROM writes").fetchone() == (1,)
    assert not old.exists() and not list(tmp_path.glob("**/tasks.db-*"))
    assert not (tmp_path / "tasks" / "cccccccc").exists()  # no row: not a task Ghost can list
    assert store.has_checkpoint(A)
    again = TaskStore(tmp_path)  # a second start moves nothing and loses nothing
    assert sorted(r.task_id for r in again.all()) == [A, B]


def test_the_split_overwrites_the_old_file_before_deleting_it(tmp_path, monkeypatch):
    conn = make_db(tmp_path / "tasks.db", [A])
    old_index(conn, [(A, "first")])
    conn.close()
    seen = []
    real = store_module.shred_file

    def spy(path, *, unlink=True):
        seen.append(path.name)
        real(path, unlink=unlink)

    monkeypatch.setattr(store_module, "shred_file", spy)
    TaskStore(tmp_path)
    assert "tasks.db" in seen


def test_an_old_file_that_is_not_what_ghost_writes_is_left_alone(tmp_path):
    conn = make_db(tmp_path / "tasks.db", [A])
    old_index(conn, [(A, "first")])
    conn.execute("CREATE TRIGGER keep BEFORE DELETE ON checkpoints BEGIN SELECT RAISE(IGNORE); END")
    conn.commit()
    conn.close()
    store = TaskStore(tmp_path)
    assert store.all() == [] and (tmp_path / "tasks.db").is_file()
    (tmp_path / "tasks.db").unlink()
    (tmp_path / "tasks.db").write_bytes(b"not a database" * 20)
    TaskStore(tmp_path)  # does not crash, does not delete what it cannot read
    assert (tmp_path / "tasks.db").is_file()


def test_a_forgotten_task_does_not_come_back_when_the_split_was_left_unfinished(
    tmp_path, monkeypatch
):
    """A164 (the architect's probe): task B cannot be copied, so the old file stays. Task A was
    moved, then forgotten; the next start must not bring it back."""
    conn = make_db(tmp_path / "tasks.db", [A, B])
    old_index(conn, [(A, "first"), (B, "second")])
    conn.close()
    real = TaskStore._copy_task

    def copy(self, src, row, schemas):
        if row.task_id == B:
            raise OSError("a scanner has it open")
        real(self, src, row, schemas)

    monkeypatch.setattr(TaskStore, "_copy_task", copy)
    store = TaskStore(tmp_path)
    assert [r.task_id for r in store.all()] == [A] and (tmp_path / "tasks.db").is_file()
    with closing(sqlite3.connect(tmp_path / "tasks.db")) as c:  # A left the old file at once
        assert c.execute("SELECT task_id FROM ghost_tasks").fetchall() == [(B,)]
        assert c.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = ?", (A,)
        ).fetchone() == (0,)
    assert forget_tasks(store, [A]) == [A]
    again = TaskStore(tmp_path)  # the second start: B fails again, A must stay gone
    assert again.all() == [] and not again.task_dir(A).exists()


def test_a_task_that_was_moved_keeps_its_newer_row_when_the_split_runs_again(tmp_path, monkeypatch):
    """A164: the old rows could not be deleted (so the split runs again): the index row of a moved
    task is not overwritten by its old copy."""
    conn = make_db(tmp_path / "tasks.db", [A])
    old_index(conn, [(A, "first")])
    conn.close()
    real = TaskStore._drop_moved

    def refuse(src, task_id, schemas):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(TaskStore, "_drop_moved", staticmethod(refuse))
    store = TaskStore(tmp_path)
    assert (tmp_path / "tasks.db").is_file()
    store.set_state(A, "resumable", "newer")
    monkeypatch.setattr(TaskStore, "_drop_moved", staticmethod(real))
    again = TaskStore(tmp_path)
    assert again.get(A).reason == "newer" and not (tmp_path / "tasks.db").exists()


def test_the_split_ignores_rows_with_ids_that_are_not_ghosts(tmp_path):
    conn = make_db(tmp_path / "tasks.db", [A])
    old_index(conn, [(A, "good"), ("../../evil", "bad"), ("zzzzzzzz", "bad2")])
    conn.close()
    store = TaskStore(tmp_path)
    assert [r.task_id for r in store.all()] == [A]
    assert not (tmp_path.parent / "evil").exists()


def test_shred_tree_of_a_missing_folder_is_not_an_error(tmp_path):
    shred_tree(tmp_path / "nothing")


def test_listing_and_forgetting_need_no_loop_library_and_open_no_box_file(tmp_path):
    """A150, A156: the host's `ghost tasks` and `ghost forget` never load LangGraph."""
    store = TaskStore(tmp_path)
    store.register(A, "x")
    make_db(store.db_path(A), [A]).close()
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from ghost.agent.store import TaskStore, forget_tasks\n"
        f"s = TaskStore(Path({str(tmp_path)!r}))\n"
        "assert [r.task_id for r in s.all()] == [" + repr(A) + "]\n"
        f"assert forget_tasks(s, [{A!r}]) == [{A!r}]\n"
        "assert 'langgraph' not in sys.modules\n"
        "assert not s.task_dir(" + repr(A) + ").exists()\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
