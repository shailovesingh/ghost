"""SQLite audit log (stdlib only). One row per executor call.

A connection is opened per operation: simple, thread-safe, and nothing stays locked.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ghost.log import redact, scrub
from ghost.tools.base import MCP_CALL, WEB_SEARCH, reads_private_data

_COLUMNS = (
    "caller",
    "tool",
    "risk",
    "args_json",
    "decision",
    "reason",
    "approved",
    "ops_hash",
    "status",
    "verified",
    "error",
    "duration_ms",
    "task_id",
    "call_id",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    caller TEXT NOT NULL,
    tool TEXT NOT NULL,
    risk INTEGER,
    args_json TEXT,
    decision TEXT,
    reason TEXT,
    approved INTEGER,
    ops_hash TEXT,
    status TEXT NOT NULL,
    verified INTEGER,
    error TEXT,
    duration_ms INTEGER,
    task_id TEXT,
    call_id TEXT
)
"""
# Added in Phase 4. An audit log made by an older Ghost lacks them: they are added, not rebuilt.
_NEW_COLUMNS = ("task_id", "call_id")
ARGS_CAP = 4096


def _service_of(args_json: str | None) -> str | None:
    """The `service` of a logged call, or None if there is any doubt (cut, not JSON, a key twice):
    None counts as private."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("a key twice")
        return out

    try:
        args = json.loads(args_json or "", object_pairs_hook=once)
    except (ValueError, RecursionError):
        return None
    service = args.get("service") if isinstance(args, dict) else None
    return service if isinstance(service, str) else None


class AuditLog:
    def __init__(self, db_path: Path, secrets: Iterable[str] = ()) -> None:
        self.db_path = db_path
        self._secrets = [s for s in secrets if s]
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)
            have = {row[1] for row in conn.execute("PRAGMA table_info(audit)")}
            for column in _NEW_COLUMNS:
                if column not in have:
                    conn.execute(f"ALTER TABLE audit ADD COLUMN {column} TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS audit_call ON audit (task_id, call_id)")

    def _connect(self) -> sqlite3.Connection:
        # Callers use `with closing(conn), conn:` (closes, and commits on success).
        return sqlite3.connect(self.db_path, timeout=5)

    def _clean(self, fields: dict[str, Any]) -> dict[str, Any]:
        unknown = set(fields) - set(_COLUMNS)
        if unknown:
            raise ValueError(f"unknown audit columns: {sorted(unknown)}")
        # Any text may come from the model or a file name; a lone surrogate would make the
        # insert fail and leave the call without a row.
        out = {k: scrub(v) if isinstance(v, str) else v for k, v in fields.items()}
        for key in ("args_json", "reason", "error"):
            if isinstance(out.get(key), str):
                out[key] = redact(out[key], self._secrets)
        args = out.get("args_json")
        if isinstance(args, str) and len(args) > ARGS_CAP:
            out["args_json"] = args[:ARGS_CAP] + "...[truncated]"
        return out

    def record(self, **fields: Any) -> int:
        """Insert a row (use status='started' before acting) and return its id."""
        clean = self._clean(fields)
        clean["ts"] = datetime.now(UTC).isoformat(timespec="milliseconds")
        cols = ", ".join(clean)
        marks = ", ".join("?" for _ in clean)
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(f"INSERT INTO audit ({cols}) VALUES ({marks})", list(clean.values()))
            row_id = cur.lastrowid
        assert row_id is not None
        return row_id

    def update(self, row_id: int, **fields: Any) -> None:
        clean = self._clean(fields)
        sets = ", ".join(f"{c} = ?" for c in clean)
        with closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE audit SET {sets} WHERE id = ?", [*clean.values(), row_id])

    def find_call(self, task_id: str, call_id: str) -> dict[str, Any] | None:
        """The newest row of one call of one task, or None (a resumed task asks what happened)."""
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM audit WHERE task_id = ? AND call_id = ? ORDER BY id DESC LIMIT 1",
                (task_id, call_id),
            ).fetchone()
        return dict(row) if row else None

    def task_rows(self, task_id: str) -> list[dict[str, Any]]:
        """Every row of one task, oldest first (its calls and the rows that close it)."""
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM audit WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def last_call_number(self, task_id: str) -> int:
        """The highest call number of one task that has an audit row (0 if none)."""
        with closing(self._connect()) as conn:
            (n,) = conn.execute(
                "SELECT MAX(CAST(call_id AS INTEGER)) FROM audit WHERE task_id = ?", (task_id,)
            ).fetchone()
        return n or 0

    def read_private(self, task_id: str) -> bool:
        """True if a call of this task read something private (`reads_private_data`, and not
        refused): the D29 mark, rebuilt from the audit log. An approved call to a service counts
        whatever its end."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT tool, risk, args_json FROM audit WHERE task_id = ? "
                "AND (status IN ('started', 'ok', 'error', 'cancelled') "
                "OR (tool = ? AND approved = 1))",
                (task_id, MCP_CALL),
            ).fetchall()
        return any(
            reads_private_data(tool, risk, _service_of(args) if tool == MCP_CALL else None)
            for tool, risk, args in rows
        )

    def searches_sent(self, task_id: str) -> int:
        """How many web searches of this task were let through (D65), so the count holds on a
        resume: a row written before the search left, not one the owner or the policy refused."""
        with closing(self._connect()) as conn:
            (n,) = conn.execute(
                "SELECT COUNT(*) FROM audit WHERE task_id = ? AND tool = ? "
                "AND status IN ('started', 'ok', 'error', 'cancelled') "
                "AND (approved = 1 OR decision = 'allow')",
                (task_id, WEB_SEARCH),
            ).fetchone()
        return n

    def latest(self, limit: int = 20) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
