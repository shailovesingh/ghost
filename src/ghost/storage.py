"""SQLite audit log (stdlib only). One row per executor call.

A connection is opened per operation: simple, thread-safe, and nothing stays locked.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ghost.log import redact, scrub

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
    duration_ms INTEGER
)
"""
ARGS_CAP = 4096


class AuditLog:
    def __init__(self, db_path: Path, secrets: Iterable[str] = ()) -> None:
        self.db_path = db_path
        self._secrets = [s for s in secrets if s]
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)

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

    def latest(self, limit: int = 20) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
