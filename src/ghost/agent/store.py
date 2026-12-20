"""Where saved tasks live: `tasks.db` in Ghost's data folder, apart from the audit log.

LangGraph keeps each task's state in two tables of this file (see `graph.py`). This module adds
a small table of Ghost's own, `ghost_tasks`, so that `ghost tasks` can list what can be resumed
without importing LangGraph, and a lock file per task ("one task, one process").

Everything in here is untrusted when read back: it is a file the owner (or anything running as the
owner) can edit. It decides nothing about what an action may do (decision D33, D35).

Plain `sqlite3`. `secure_delete` is on, so a deleted task's text is overwritten in the file and
not just unlinked; the disk itself can still hold traces (documented limit).
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from ghost.platform import try_lock_file

RETENTION_DAYS = 7  # an interrupted task is forgotten after this long (decision D35)
TITLE_CHARS = 80

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ghost_tasks (
    task_id TEXT PRIMARY KEY,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
)
"""


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    created: str
    updated: str
    title: str
    state: str  # "running" (or crashed: nobody holds its lock) or "resumable"
    reason: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TaskStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.path = data_dir / "tasks.db"
        data_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    def connection(self) -> sqlite3.Connection:
        """A long-lived connection for LangGraph's saver."""
        return self._connect()

    # -- the table ----------------------------------------------------------------------

    def register(self, task_id: str, title: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO ghost_tasks (task_id, created, updated, title, state) "
                "VALUES (?, ?, ?, ?, 'running')",
                (task_id, _now(), _now(), title[:TITLE_CHARS]),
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
                "SELECT task_id, created, updated, title, state, reason FROM ghost_tasks "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return TaskRow(*row) if row else None

    def all(self) -> list[TaskRow]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT task_id, created, updated, title, state, reason FROM ghost_tasks "
                "ORDER BY updated DESC"
            ).fetchall()
        # The file is not trusted: a row whose id is not one Ghost made is not listed, and so is
        # never used for a path, a lock or `forget` (A90).
        return [row for row in (TaskRow(*r) for r in rows) if valid_id(row.task_id)]

    def expired(self, now: datetime | None = None) -> list[str]:
        """Ids of tasks not touched for `RETENTION_DAYS` days."""
        limit = ((now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS)).isoformat(
            timespec="seconds"
        )
        return [r.task_id for r in self.all() if r.updated < limit]

    def remove(self, task_id: str) -> None:
        """Forget the row, and shrink the file so the text is not left in free pages."""
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM ghost_tasks WHERE task_id = ?", (task_id,))
        self.compact()

    def compact(self) -> None:
        """Write the log into the file and cut it, so deleted text is not kept in `-wal`."""
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # -- one process per task -----------------------------------------------------------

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


def valid_id(task_id: str) -> bool:
    """Ids are 8 hex digits made by Ghost; anything else (a path, `..`) is refused before it is
    used in a file name."""
    return len(task_id) == 8 and all(c in "0123456789abcdef" for c in task_id)
