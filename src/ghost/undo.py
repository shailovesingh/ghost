"""Old versions of files Ghost replaced (Phase 9a): `data/undo/<task id or "cli">/`.

Each replacement keeps two files under a generated name: the old bytes (`.old`) and a small record
(`.json`: the original path, both SHA-256, the time). The folder is Ghost's data folder, which no
tool can reach and the box is not granted. Backups are deleted after `KEEP_DAYS` days, or with
`ghost forget`. Undo itself is planned (9e).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

from ghost.agent.store import RETENTION_DAYS, shred_file, shred_tree, valid_id

log = logging.getLogger("ghost.undo")

KEEP_DAYS = RETENTION_DAYS


class Record(BaseModel):
    path: str
    old_sha256: str
    new_sha256: str
    time: str


def _root(data_dir: Path) -> Path:
    return data_dir / "undo"


def save(data_dir: Path, task_id: str | None, path: Path, old: bytes, new: bytes) -> None:
    """Keep the old bytes. Raises `OSError` if they are not safely on disk: change nothing then."""
    folder = _root(data_dir) / (task_id if task_id and valid_id(task_id) else "cli")
    folder.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(8)
    record = Record(
        path=str(path),
        old_sha256=hashlib.sha256(old).hexdigest(),
        new_sha256=hashlib.sha256(new).hexdigest(),
        time=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    for suffix, data in ((".old", old), (".json", record.model_dump_json().encode("utf-8"))):
        with open(folder / (name + suffix), "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())


def forget(data_dir: Path, task_id: str) -> bool:
    """Delete the backups of one task ("cli": of the command line). True if there were any.
    Never raises."""
    if not (valid_id(task_id) or task_id == "cli"):
        return False
    folder = _root(data_dir) / task_id
    if not folder.is_dir():
        return False
    try:
        shred_tree(folder)
    except OSError:
        log.warning("the backups of %s could not be deleted completely", task_id, exc_info=True)
        return False
    return True


def tasks_with_backups(data_dir: Path) -> list[str]:
    try:
        return [p.name for p in _root(data_dir).iterdir() if p.is_dir()]
    except FileNotFoundError:
        return []


def expire(data_dir: Path, now: float | None = None) -> None:
    """Delete backups older than `KEEP_DAYS` days (when a task starts). Never raises."""
    limit = (time.time() if now is None else now) - KEEP_DAYS * 86_400
    try:
        for name in tasks_with_backups(data_dir):
            folder = _root(data_dir) / name
            for file in folder.iterdir():
                if file.is_file() and file.stat().st_mtime < limit:
                    shred_file(file)
            with contextlib.suppress(OSError):
                folder.rmdir()  # only if nothing is left in it
    except OSError:
        log.warning("old backups could not all be deleted", exc_info=True)
