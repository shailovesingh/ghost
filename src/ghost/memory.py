"""Ghost's memory: preferences the owner approved, and a short history of finished tasks.

One SQLite file, `memory.db` in the data folder, plain `sqlite3`, one connection per operation (as
`storage.AuditLog` and `agent.store.TaskStore` do). Nothing here is a permission: the policy, the
executor and the approval rules never read this file (decision D51), and what is read back is
checked row by row (`Preference`, `HistoryEntry`), so a damaged or edited row is skipped and
counted, never trusted.

Deleting is secure (decisions D35, D52): `PRAGMA secure_delete`, the FTS5 `secure-delete` option, a
rebuild of the search index from what is left, and a checkpoint that cuts the log, so the deleted
words are not left in the `-wal` file or in free pages. The disk itself can still hold traces
(wear levelling, backups): a documented limit.

Pure stdlib plus Pydantic. No platform code.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ghost.log import redact, scrub

log = logging.getLogger("ghost.memory")

# Fixed limits, not settings (the D24 approach: a setting is one edit from being switched off).
MAX_PREFERENCES = 30
PREFERENCE_CHARS = 300
PROMPT_CHARS = 3000  # all preferences together, as they appear in the system prompt
HISTORY_KEEP = 500  # the newest entries kept
HISTORY_DAYS = 180  # nothing older is kept
SEARCH_MAX = 10
TASK_CHARS = 2000
RECORD_CHARS = 4000
SUMMARY_CHARS = 2000
QUERY_CHARS = 200
_QUERY_WORDS = 12
_MIN_SQLITE = (3, 42, 0)  # FTS5's `secure-delete` option


@dataclass(frozen=True)
class Forgotten:
    """What a delete did: how many rows went, and whether the old text is gone from the file too.
    `file_clean` is False when another program holds `memory.db` open in a read transaction: SQLite
    cannot cut the log or reuse the pages until it lets go, so the old text stays in the file."""

    deleted: int
    file_clean: bool = True


Source = Literal["owner", "agent"]  # who proposed it (the owner approved it either way)
Status = Literal["done", "failed", "needs_user", "unfinished", "stopped", "cancelled"]

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS preferences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL,
        created TEXT NOT NULL,
        source TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        ended TEXT NOT NULL,
        task TEXT NOT NULL,
        status TEXT NOT NULL,
        record TEXT NOT NULL,
        summary TEXT NOT NULL,
        resumed INTEGER NOT NULL DEFAULT 0
    )
    """,
    # The index holds no text of its own (`content='history'`). Stemming: "invoices" finds
    # "invoice". There is no delete trigger on purpose: after a delete the index is rebuilt from
    # the rows that are left (see `_delete`), which also works when a row was edited by hand.
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS history_fts USING fts5(
        task, record, summary, content='history', content_rowid='id',
        tokenize='porter unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS history_added AFTER INSERT ON history BEGIN
        INSERT INTO history_fts (rowid, task, record, summary)
        VALUES (new.id, new.task, new.record, new.summary);
    END
    """,
)


_M = TypeVar("_M", bound=BaseModel)


class MemoryRefused(Exception):
    """The text was not stored, for a reason the owner (or the model) can act on."""


def check_text(text: str, limit: int = PREFERENCE_CHARS) -> str:
    """The shape of a preference: one line of printable characters, 1..`limit` long. Returns the
    text without surrounding spaces. Raises `ValueError`. Control, bidi and other invisible
    characters would let a line look different on screen than it is to the model (the approval
    text is built from it), so they are refused rather than escaped."""
    text = text.strip(" ")
    if not text:
        raise ValueError("the text is empty")
    if len(text) > limit:
        raise ValueError(f"the text is {len(text)} characters; at most {limit} are kept")
    if not text.isprintable():
        raise ValueError("the text has a control, line-break or invisible character")
    return text


class Preference(BaseModel):
    """A standing preference, as read back (checked, because the file is not trusted)."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(ge=1)
    text: str
    created: str = Field(max_length=40)
    source: Source

    @field_validator("text")
    @classmethod
    def _shape(cls, v: str) -> str:
        return check_text(v)


class HistoryEntry(BaseModel):
    """One finished task, as read back. `summary` is the model's own claim, not checked by Ghost."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(ge=1)
    task_id: str = Field(max_length=64)
    ended: str = Field(max_length=40)
    task: str = Field(max_length=TASK_CHARS + 50)
    status: Status
    record: str = Field(max_length=RECORD_CHARS + 50)  # Ghost's own action lines
    summary: str = Field(max_length=SUMMARY_CHARS + 50)
    resumed: bool


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def match_query(query: str) -> str:
    """An FTS5 query from free words: every word quoted (so no operator, column filter or syntax
    error can come from the text), all of them required. Raises `ValueError` without a word."""
    words = re.findall(r"\w+", query)[:_QUERY_WORDS]
    if not words:
        raise ValueError("the search has no words")
    return " ".join('"' + w + '"' for w in words)


def fit_prompt(preferences: Iterable[Preference]) -> list[Preference]:
    """The preferences that go into the system prompt: newest first, until `PROMPT_CHARS` are used
    (each costs its text and a few characters for its number). Older ones are left out."""
    chosen, used = [], 0
    for p in sorted(preferences, key=lambda p: p.id, reverse=True):
        cost = len(p.text) + len(str(p.id)) + 6
        if used + cost > PROMPT_CHARS:
            break
        chosen.append(p)
        used += cost
    return chosen


class MemoryStore:
    _timeout = 5.0  # seconds to wait for another connection (a test makes it short)

    def __init__(self, data_dir: Path, secrets: Iterable[str] = ()) -> None:
        if sqlite3.sqlite_version_info < _MIN_SQLITE:
            raise sqlite3.NotSupportedError(
                f"memory needs SQLite {'.'.join(map(str, _MIN_SQLITE))} or newer for a secure "
                f"delete of its search index (this is {sqlite3.sqlite_version}); set "
                "GHOST_MEMORY=false"
            )
        self.path = data_dir / "memory.db"
        self._secrets = [s for s in secrets if s]
        data_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL")
            for statement in _SCHEMA:
                conn.execute(statement)
            # Persistent: FTS5 itself then overwrites what it removes from the index.
            conn.execute("INSERT INTO history_fts (history_fts, rank) VALUES ('secure-delete', 1)")

    def _connect(self) -> sqlite3.Connection:
        # Callers use `with closing(conn), conn:` (closes, and commits on success).
        conn = sqlite3.connect(self.path, timeout=self._timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA secure_delete = ON")  # per connection: freed pages are zeroed
        return conn

    # -- preferences --------------------------------------------------------------------

    def add_preference(self, text: str, source: Source, now: datetime | None = None) -> Preference:
        """Store one preference. Raises `MemoryRefused` (secret-like, duplicate, store full) or
        `ValueError` (a bad shape). The caller has already had the owner's `y` for this text."""
        text = scrub(text)
        try:
            text = check_text(text)
        except ValueError as e:
            raise MemoryRefused(str(e)) from None
        if redact(text, self._secrets) != text:
            raise MemoryRefused("the text looks like a key, a token or a secret: it is not stored")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")  # the count and the insert are one step
            rows = conn.execute("SELECT text FROM preferences").fetchall()
            if any(r["text"].casefold() == text.casefold() for r in rows):
                raise MemoryRefused("a preference with this text is already stored")
            if len(rows) >= MAX_PREFERENCES:
                raise MemoryRefused(
                    f"{MAX_PREFERENCES} preferences are stored (the most): forget one first"
                )
            created = _stamp(now or _now())
            cur = conn.execute(
                "INSERT INTO preferences (text, created, source) VALUES (?, ?, ?)",
                (text, created, source),
            )
            new_id = cur.lastrowid
        assert new_id is not None
        return Preference(id=new_id, text=text, created=created, source=source)

    def preferences(self) -> tuple[list[Preference], int]:
        """All preferences, oldest first, and how many rows were skipped as damaged."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM preferences ORDER BY id").fetchall()
        return _valid(Preference, rows)

    def count(self, table: Literal["preferences", "history"], which: int | None = None) -> int:
        """How many rows a table has (or whether row `which` exists: 1 or 0). Damaged rows count:
        this is for checking that a delete did what it said."""
        where, params = ("", ()) if which is None else (" WHERE id = ?", (which,))
        with closing(self._connect()) as conn:
            (n,) = conn.execute(f"SELECT COUNT(*) FROM {table}{where}", params).fetchone()
        return n

    def forget_preferences(self, which: int | None) -> Forgotten:
        """Delete one preference by id, or all (`None`)."""
        return self._delete("preferences", which)

    # -- history ------------------------------------------------------------------------

    def add_history(
        self,
        *,
        task_id: str,
        task: str,
        status: Status,
        record: str,
        summary: str,
        resumed: bool,
        now: datetime | None = None,
    ) -> int:
        """Store the entry of a task that ended for good, then drop what is too old or too many.
        Secrets are masked like in the audit log (a key typed into a task is not kept)."""
        moment = now or _now()

        def clean(text: str, limit: int) -> str:
            return _cut(redact(scrub(text), self._secrets), limit)

        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO history (task_id, ended, task, status, record, summary, resumed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    clean(task_id, 64),
                    _stamp(moment),
                    clean(task, TASK_CHARS),
                    status,
                    clean(record, RECORD_CHARS),
                    clean(summary, SUMMARY_CHARS),
                    int(resumed),
                ),
            )
            new_id = cur.lastrowid
        assert new_id is not None
        try:
            self.prune(moment)
        except (sqlite3.Error, OSError):
            # The entry is saved; only the tidy-up failed (a foreign writer held the file). The
            # next entry prunes again. It must not be reported as "could not be saved" (A133).
            log.exception("the history could not be pruned")
        return new_id

    def prune(self, now: datetime | None = None) -> int:
        """Delete entries older than `HISTORY_DAYS` days and all but the newest `HISTORY_KEEP`."""
        oldest = _stamp((now or _now()) - timedelta(days=HISTORY_DAYS))
        return self._delete(
            "history",
            None,
            "ended < ? OR id NOT IN (SELECT id FROM history ORDER BY id DESC LIMIT ?)",
            (oldest, HISTORY_KEEP),
        ).deleted

    def history(self, limit: int = 20) -> tuple[list[HistoryEntry], int]:
        """The newest entries (newest first) and how many rows were skipped as damaged."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return _valid(HistoryEntry, rows)

    def search(self, query: str, limit: int = 5) -> tuple[list[HistoryEntry], int]:
        """Entries that contain every word of `query` (stemmed), newest first, at most
        `min(limit, SEARCH_MAX)`. Raises `ValueError` for a query without a word."""
        match = match_query(query)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT h.* FROM history_fts JOIN history h ON h.id = history_fts.rowid "
                "WHERE history_fts MATCH ? ORDER BY h.id DESC LIMIT ?",
                (match, min(limit, SEARCH_MAX)),
            ).fetchall()
        return _valid(HistoryEntry, rows)

    def forget_history(self, which: int | None) -> Forgotten:
        """Delete one entry by id, or all (`None`)."""
        return self._delete("history", which)

    # -- deleting for good --------------------------------------------------------------

    def _delete(
        self,
        table: Literal["preferences", "history"],
        which: int | None,
        where: str | None = None,
        params: tuple[object, ...] = (),
    ) -> Forgotten:
        """Delete rows, then make sure their text is gone from the file: freed pages were zeroed
        (`secure_delete`), the search index is rebuilt from the rows that are left, and the log is
        written into the file and cut, so no old copy waits in `-wal`. The checkpoint's answer is
        read (A131): if a foreign reader kept it from finishing, the result says the file is not
        clean, because the old text is then still in it."""
        if where is None:
            where, params = (
                ("1" if which is None else "id = ?"),
                (() if which is None else (which,)),
            )
        with closing(self._connect()) as conn:
            with conn:
                deleted = conn.execute(f"DELETE FROM {table} WHERE {where}", params).rowcount
                if deleted and table == "history":
                    conn.execute("INSERT INTO history_fts (history_fts) VALUES ('rebuild')")
            clean = True
            if deleted:
                busy, log_frames, checkpointed = conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                ).fetchone()
                clean = busy == 0 and checkpointed == log_frames
        return Forgotten(deleted, clean)


def _valid(model: type[_M], rows: Iterable[sqlite3.Row]) -> tuple[list[_M], int]:
    good: list[_M] = []
    damaged = 0
    for row in rows:
        try:
            good.append(model.model_validate(dict(row)))
        except ValidationError:
            damaged += 1
    return good, damaged
