"""Where saved tasks live: one folder per task in `data/tasks/`, apart from the audit log.

    data/tasks/index.db        the list `ghost tasks` shows (id, title, state, dates): host only
    data/tasks/<id>/tasks.db   the task's saved state (LangGraph's checkpoints), box-writable
    data/tasks/<id>/tmp/       the task's own temporary folder, box-writable

Only the folder of one task is ever granted to the box, and only to a capability SID made for that
task (Phase 8b, D59 as amended by the owner after review finding A150): a compromised box can reach
nothing of another task, and `forget` removes everything it made (the whole folder). The index
is the host's own, so what `ghost tasks` shows never comes from the box. Locks stay in
`data/locks/`, which only the host process uses.

Everything read from a task's folder is untrusted: the box can write it, and so can anything else
running as the owner. It decides nothing about what an action may do (decisions D33, D35). The host
opens a task's `tasks.db` defensively (`_harden`) and refuses one that has more than the two tables
LangGraph makes (a trigger or a view could make a delete do something else).

Plain `sqlite3`. A forgotten task's files are overwritten with zeros before they are unlinked (the
disk itself can still hold traces: documented limit).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Protocol

from ghost.agent.errors import TaskBusy
from ghost.platform import try_lock_file

log = logging.getLogger("ghost.agent")

RETENTION_DAYS = 7  # an interrupted task is forgotten after this long (decision D35)
TITLE_CHARS = 80
TASK_CHARS = 2000  # the task's own words, kept by the host where the box cannot write (A151)
DB_NAME = "tasks.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ghost_tasks (
    task_id TEXT PRIMARY KEY,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    private INTEGER NOT NULL DEFAULT 0,
    follow_up INTEGER NOT NULL DEFAULT 0
)
"""
# Added in Phase 9b (D68): an index.db made before gets them.
_NEW_COLUMNS = ("private", "follow_up")
_TASK_TABLES = frozenset({"checkpoints", "writes"})  # LangGraph's, the only tables of a task's db
_OLD_TABLES = _TASK_TABLES | {"ghost_tasks"}  # before Phase 8b / in round 1: one shared file
_CREATE = re.compile(r"CREATE TABLE (IF NOT EXISTS )?\"?(checkpoints|writes)\"? \(", re.IGNORECASE)
_REPARSE = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a junction or a link


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    created: str
    updated: str
    title: str
    state: str  # "running" (or crashed: nobody holds its lock) or "resumable"
    reason: str
    task: str = ""  # what the owner asked, as the host recorded it ('' for an older task)
    private: bool = False  # it inherited the D29 mark from an earlier task of its chat (D68)
    follow_up: bool = False  # it was a reply: its summary is not kept in the history


class Store(Protocol):
    """What the loop (`graph.py`) needs of the place it saves to. The host's `TaskStore` does all of
    it; in the box `BoxStore` opens the one database and leaves the rest to the host."""

    def register(
        self, task_id: str, task: str, *, private: bool = False, follow_up: bool = False
    ) -> None: ...

    def set_state(self, task_id: str, state: str, reason: str = "") -> None: ...

    def connection(self, task_id: str) -> sqlite3.Connection: ...

    def remove(self, task_id: str) -> None: ...


_COLUMNS = "task_id, created, updated, title, state, reason, task, private, follow_up"


def _row(values: tuple) -> TaskRow:
    return TaskRow(*values[:7], private=bool(values[7]), follow_up=bool(values[8]))


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def valid_id(task_id: str) -> bool:
    """Ids are 8 hex digits made by Ghost; anything else (a path, `..`) is refused before it is
    used in a file name."""
    return len(task_id) == 8 and all(c in "0123456789abcdef" for c in task_id)


# --- opening a file the box could write ---------------------------------------------------------


def _harden(conn: sqlite3.Connection) -> None:
    """No unsafe SQL functions from the file's own schema, and no changes to SQLite's own tables."""
    conn.execute("PRAGMA trusted_schema = OFF")
    setconfig = getattr(conn, "setconfig", None)  # Python 3.12+
    if setconfig is not None:
        setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)  # type: ignore[attr-defined]


def _check_schema(conn: sqlite3.Connection, allowed: frozenset[str]) -> None:
    """Refuse a file that has anything but the expected plain tables (and the indexes SQLite makes
    for their keys): a trigger or a view in a file the box wrote can change what a DELETE does."""
    for kind, name, table, sql in conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master"
    ).fetchall():
        if kind == "table" and name in allowed and "VIRTUAL" not in (sql or "").upper():
            continue
        if kind == "index" and name.startswith("sqlite_autoindex_") and table in allowed:
            continue
        raise sqlite3.DatabaseError(f"unexpected {kind} {name!r} in the saved task file")


def open_checked(path: Path, allowed: frozenset[str], *, timeout: float = 5) -> sqlite3.Connection:
    """A connection to a database somebody else may have written: hardened and schema-checked."""
    conn = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
    try:
        _harden(conn)
        _check_schema(conn, allowed)
        conn.execute("PRAGMA secure_delete = ON")
    except BaseException:
        conn.close()
        raise
    return conn


# --- deleting: overwrite, then unlink -----------------------------------------------------------


def shred_file(path: Path, *, unlink: bool = True) -> None:
    """Overwrite a file with zeros (flushed to disk), then delete it. A copy the disk keeps
    elsewhere (a snapshot, a remapped block) is not reached: documented limit."""
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    size = path.stat().st_size
    if size:
        zeros = bytes(1 << 16)
        with open(path, "r+b", buffering=0) as f:
            left = size
            while left > 0:
                left -= f.write(zeros[: min(left, len(zeros))])
            os.fsync(f.fileno())
    if unlink:
        path.unlink()


def shred_tree(folder: Path) -> None:
    """Delete a task's folder and everything in it (the box may have made any files in it). A link
    or junction is removed itself and never followed. Raises `OSError` for what cannot be deleted
    (after trying every other file)."""
    problem: OSError | None = None
    if not folder.is_dir() and not folder.is_symlink():
        return
    for entry in list(os.scandir(folder)):
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
            link = entry.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)
            if link:
                if entry.is_dir(follow_symlinks=False):
                    os.rmdir(path)
                else:
                    os.unlink(path)
            elif entry.is_dir(follow_symlinks=False):
                shred_tree(path)
            else:
                shred_file(path)
        except OSError as e:
            problem = problem or e
    if problem is not None:
        raise problem
    os.rmdir(folder)


# --- the host's store ---------------------------------------------------------------------------


class TaskStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.dir = data_dir / "tasks"
        self.path = self.dir / "index.db"
        self.dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)
            if self._missing_columns(conn):  # only then is the write lock needed (A200)
                # two Ghosts started together: the second waits here, then sees the columns (A194)
                conn.execute("BEGIN IMMEDIATE")
                for column in self._missing_columns(conn):
                    conn.execute(
                        f"ALTER TABLE ghost_tasks ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )
        for old in (data_dir / "tasks.db", self.dir / DB_NAME):
            if old.is_file():
                self._split_old_file(old)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    # -- one folder per task ------------------------------------------------------------------

    def task_dir(self, task_id: str) -> Path:
        if not valid_id(task_id):
            raise ValueError(f"not a task id: {task_id[:40]!r}")
        return self.dir / task_id

    def db_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / DB_NAME

    def connection(self, task_id: str) -> sqlite3.Connection:
        """A long-lived connection to the task's state, for LangGraph's saver. Raises
        `sqlite3.DatabaseError` for a file that is not what Ghost writes."""
        folder = self.task_dir(task_id)
        folder.mkdir(exist_ok=True)
        return open_checked(folder / DB_NAME, _TASK_TABLES)

    def has_checkpoint(self, task_id: str) -> bool:
        """Is there a saved step to continue from? (The file is the box's: it is opened
        defensively, and any trouble reading it counts as "no".)"""
        if not self.db_path(task_id).is_file():
            return False
        try:
            with closing(open_checked(self.db_path(task_id), _TASK_TABLES)) as conn:
                row = conn.execute(
                    "SELECT 1 FROM checkpoints WHERE thread_id = ? LIMIT 1", (task_id,)
                ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    # -- the index ------------------------------------------------------------------------------

    @staticmethod
    def _missing_columns(conn: sqlite3.Connection) -> list[str]:
        have = {row[1] for row in conn.execute("PRAGMA table_info(ghost_tasks)")}
        return [c for c in _NEW_COLUMNS if c not in have]

    def register(
        self, task_id: str, task: str, *, private: bool = False, follow_up: bool = False
    ) -> None:
        """A new task: its folder, and its row (the title is the start of `task`; the whole text is
        kept here, in the host's own file, for the history entry of a resumed task). `private` and
        `follow_up` are what a resume cannot learn from the task's own audit rows (D68)."""
        self.task_dir(task_id).mkdir(exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO ghost_tasks "
                "(task_id, created, updated, title, state, task, private, follow_up) "
                "VALUES (?, ?, ?, ?, 'running', ?, ?, ?)",
                (
                    task_id,
                    _now(),
                    _now(),
                    task[:TITLE_CHARS],
                    task[:TASK_CHARS],
                    private,
                    follow_up,
                ),
            )

    def set_state(self, task_id: str, state: str, reason: str = "") -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE ghost_tasks SET state = ?, reason = ?, updated = ? WHERE task_id = ?",
                (state, reason[:300], _now(), task_id),
            )

    def get(self, task_id: str) -> TaskRow | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM ghost_tasks WHERE task_id = ?",
                (task_id,),  # noqa: S608
            ).fetchone()
        return _row(row) if row else None

    def all(self) -> list[TaskRow]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM ghost_tasks ORDER BY updated DESC"  # noqa: S608
            ).fetchall()
        return [row for row in map(_row, rows) if valid_id(row.task_id)]

    def expired(self, now: datetime | None = None) -> list[str]:
        """Ids of tasks not touched for `RETENTION_DAYS` days."""
        limit = ((now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS)).isoformat(
            timespec="seconds"
        )
        return [r.task_id for r in self.all() if r.updated < limit]

    def remove(self, task_id: str) -> None:
        """Forget the task: its whole folder (the box's files included) is overwritten and deleted,
        then its row. Raises `OSError` if a file could not be deleted (the row stays then, so the
        owner can try again); never opens a file the box wrote."""
        folder = self.task_dir(task_id)
        shred_tree(folder)
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM ghost_tasks WHERE task_id = ?", (task_id,))
        self.compact()

    def compact(self) -> None:
        """Write the log into the file and cut it, so deleted text is not kept in `-wal`."""
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # -- before Phase 8b: one file for every task ---------------------------------------------

    def _split_old_file(self, old: Path) -> None:
        """Before Phase 8b `data/tasks.db` held every task (round 1 of 8b had it in `data/tasks/`).
        Each task is copied into its own folder and the old file is overwritten and deleted once
        every task is safe in its folder. Each task's rows leave the old file as soon as its copy is
        committed, so a run that stops half way, and runs again at the next start, cannot bring
        back a task the owner has forgotten since (A164). The file is checked like any other (it
        may have been box-written): if it is not what Ghost writes, it is left alone."""
        try:
            with closing(open_checked(old, _OLD_TABLES, timeout=1)) as src:
                rows = src.execute(
                    "SELECT task_id, created, updated, title, state, reason FROM ghost_tasks"
                ).fetchall()  # an older file has no `task` column
                schemas = dict(
                    src.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                        "AND name IN ('checkpoints', 'writes')"
                    ).fetchall()
                )
                clean = True
                for row in rows:
                    if not all(isinstance(x, str) for x in row) or not valid_id(row[0]):
                        continue  # not a task Ghost made: not kept
                    try:
                        self._copy_task(src, TaskRow(*row), schemas)
                        self._drop_moved(src, row[0], schemas)
                    except (OSError, sqlite3.Error):
                        clean = False
                        log.warning("task %s could not be moved to its own folder", row[0])
        except sqlite3.Error:
            log.warning("%s is damaged or not what Ghost wrote: left as it is", old, exc_info=True)
            return
        if not clean:
            return
        try:
            for suffix in ("", "-wal", "-shm"):
                part = Path(str(old) + suffix)
                if part.is_file():
                    shred_file(part)
        except OSError:
            log.warning("%s could not be deleted now", old, exc_info=True)
            return
        log.info("saved tasks moved into one folder each (the old file was deleted)")

    @staticmethod
    def _drop_moved(src: sqlite3.Connection, task_id: str, schemas: dict[str, str]) -> None:
        """Delete one moved task from the old file (`secure_delete` is on for this connection)."""
        with src:
            for name in schemas:  # fixed names, from the checked schema
                src.execute(f"DELETE FROM {name} WHERE thread_id = ?", (task_id,))  # noqa: S608
            src.execute("DELETE FROM ghost_tasks WHERE task_id = ?", (task_id,))

    def _copy_task(self, src: sqlite3.Connection, row: TaskRow, schemas: dict[str, str]) -> None:
        folder = self.task_dir(row.task_id)
        target = folder / DB_NAME
        if not target.exists():
            folder.mkdir(exist_ok=True)
            try:
                with closing(sqlite3.connect(target)) as dst, dst:
                    for name, sql in schemas.items():
                        if not isinstance(sql, str) or not _CREATE.match(sql):
                            raise sqlite3.DatabaseError(f"unexpected table {name!r}")
                        dst.execute(sql)
                        wanted = src.execute(
                            f"SELECT * FROM {name} WHERE thread_id = ?",  # noqa: S608 (a fixed name)
                            (row.task_id,),
                        ).fetchall()
                        if wanted:
                            marks = ",".join("?" * len(wanted[0]))
                            dst.executemany(f"INSERT INTO {name} VALUES ({marks})", wanted)  # noqa: S608
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO ghost_tasks "
                "(task_id, created, updated, title, state, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (row.task_id, row.created, row.updated, row.title, row.state, row.reason),
            )

    # -- one process per task -----------------------------------------------------------------

    def _lock_path(self, task_id: str) -> Path:
        return self.data_dir / "locks" / f"{task_id}.lock"

    def lock(self, task_id: str) -> IO[bytes] | None:
        """Hold the task's lock until the returned file is closed (or this process ends); None if
        another process holds it. `task_id` must be a safe name (`valid_id`)."""
        return try_lock_file(self._lock_path(task_id))

    def release(self, handle: IO[bytes] | None, task_id: str) -> None:
        """Let go of the lock; if the task is gone, delete its lock file as well."""
        if handle is not None:
            handle.close()
        try:
            if self.get(task_id) is None:
                self._lock_path(task_id).unlink(missing_ok=True)
        except (OSError, sqlite3.Error):
            pass  # a scanner has the file open: a stray empty lock file is harmless

    def is_running(self, task_id: str) -> bool:
        handle = self.lock(task_id)
        if handle is None:
            return True
        handle.close()
        return False


class BoxStore:
    """The box's side: it opens the one database of its own folder and nothing else. The index, the
    state of the task in it and the deleting are the host's (the folder's path comes in `Hello`)."""

    def __init__(self, folder: Path) -> None:
        self.dir = folder

    def register(
        self, task_id: str, title: str, *, private: bool = False, follow_up: bool = False
    ) -> None:
        """The host made the folder and the index row before it started the box."""

    def set_state(self, task_id: str, state: str, reason: str = "") -> None:
        """The host sets the state when the box has ended."""

    def connection(self, task_id: str) -> sqlite3.Connection:
        conn = sqlite3.connect(self.dir / DB_NAME, timeout=5, check_same_thread=False)
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    def remove(self, task_id: str) -> None:
        """The host deletes the folder when the box has ended."""


def new_task_id(store: TaskStore | None) -> str:
    while True:
        task_id = secrets.token_hex(4)
        if store is None or (store.get(task_id) is None and not store.task_dir(task_id).exists()):
            return task_id


def lock_task(store: TaskStore | None, task_id: str) -> IO[bytes] | None:
    """The task's lock, or `TaskBusy` if another Ghost process holds it."""
    if store is None:
        return None
    handle = store.lock(task_id)
    if handle is None:
        raise TaskBusy(f"task {task_id} is running in another Ghost process")
    return handle


def forget_tasks(store: TaskStore, task_ids: list[str]) -> list[str]:
    """Delete saved tasks (not one that is running): the whole folder of each is overwritten and
    removed, so what a box made in it goes too. Returns the ids that were deleted."""
    from ghost import undo  # here, not at the top: `undo` uses this module's shredding

    deleted = []
    for task_id in task_ids:
        if not valid_id(task_id) or store.get(task_id) is None:
            continue
        lock = store.lock(task_id)
        if lock is None:
            continue
        try:
            store.remove(task_id)
            undo.forget(store.data_dir, task_id)  # the old versions of files it replaced
            deleted.append(task_id)
        except OSError:
            log.warning("task %s could not be deleted completely", task_id, exc_info=True)
        finally:
            store.release(lock, task_id)
    return deleted
