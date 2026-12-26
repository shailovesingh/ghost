"""What Ghost changed, so that the owner can take it back: `data/undo/<task id or "cli">/`
(9a, 9e, D82).

One tool call keeps one journal (`<time>-<random>.json`: a list of entries), and the old bytes of
a file it replaced (`.old`). **An entry is on disk before its change is made**: if it cannot be
saved, the change is not made. So an entry may name a change that never happened (a crash between
the two), which is why undo looks at what is really there first and does nothing for such an
entry. The folder is Ghost's data folder, which no tool can reach and no box is granted. What is
read back is still not trusted: it is validated here, and every path goes through the policy again.
Journals are deleted after `KEEP_DAYS` days, or with `ghost forget`.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ghost.agent.store import RETENTION_DAYS, shred_file, shred_tree, valid_id

log = logging.getLogger("ghost.undo")

KEEP_DAYS = RETENTION_DAYS
CLI = "cli"  # the folder of changes made with `ghost run-tool`
MAX_JOURNAL_BYTES = 4 << 20  # a journal of 200 moves and their folders is well under 1 MB

_Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_PathText = Annotated[str, Field(min_length=1, max_length=4096)]
# (device, file number, size, modification time in ns): a rename keeps all four
Identity = tuple[int, int, int, int]


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Created(_Entry):
    """A file Ghost made. Undone by moving it to the Recycle Bin, if it still holds these bytes."""

    op: Literal["created"] = "created"
    path: _PathText
    sha256: _Sha
    size: int = Field(ge=0)


class Replaced(_Entry):
    """A file Ghost overwrote. The old bytes are in the journal's `.old` file."""

    op: Literal["replaced"] = "replaced"
    path: _PathText
    old_sha256: _Sha
    old_size: int = Field(ge=0)
    new_sha256: _Sha
    new_size: int = Field(ge=0)
    old_identity: Identity | None = None  # of the file before: the older entries know it by this


class MadeDir(_Entry):
    op: Literal["mkdir"] = "mkdir"
    path: _PathText


class Moved(_Entry):
    op: Literal["moved"] = "moved"
    src: _PathText  # where it was
    dst: _PathText  # where Ghost put it
    folder: bool
    identity: Identity


class Trashed(_Entry):
    op: Literal["trashed"] = "trashed"
    path: _PathText
    item: str | None = None  # where it is in the bin; None: not known (the delete did not finish)
    identity: Identity


Entry = Annotated[Created | Replaced | MadeDir | Moved | Trashed, Field(discriminator="op")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[Entry] = Field(max_length=1000)


def identity_of(st: os.stat_result) -> Identity:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def same_item(now: Identity, folder: bool, expected: Identity) -> bool:
    """A file: all four. A folder: device and file number (its content may have changed)."""
    length = 2 if folder else 4
    return now[:length] == expected[:length]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _root(data_dir: Path) -> Path:
    return data_dir / "undo"


def _name(task_id: str | None) -> str:
    return task_id if task_id and valid_id(task_id) else CLI


def folder_of(data_dir: Path, task_id: str) -> Path:
    return _root(data_dir) / _name(task_id)


def _write(path: Path, data: bytes) -> None:
    """All of it or nothing, and on the disk when this returns."""
    temp = path.with_name(path.name + ".new")
    with open(temp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


class Journal:
    """The journal of one tool call. Every method raises `OSError` if the disk refuses: the
    caller then changes nothing."""

    def __init__(self, data_dir: Path, task_id: str | None) -> None:
        self.folder = folder_of(data_dir, _name(task_id))
        # the name says the order: the newest change goes back first
        self.path = self.folder / f"{time.time_ns():020d}-{secrets.token_hex(4)}.json"
        self.entries: list[Entry] = []

    def add(self, entry: Entry, old: bytes | None = None) -> None:
        """Keep `entry` (and the bytes it replaces) before its change is made."""
        self.folder.mkdir(parents=True, exist_ok=True)
        if old is not None:
            _write(self.path.with_suffix(".old"), old)
        self.entries.append(entry)
        save(self.path, self.entries)

    def replace_last(self, entry: Entry) -> None:
        """More is known about the last change: one write, so there is always a record."""
        self.entries[-1] = entry
        save(self.path, self.entries)

    def take_back(self) -> None:
        """The change of the last entry was not made after all. Never raises: an entry too many
        does no harm, because undo checks what is there."""
        self.entries.pop()
        with contextlib.suppress(OSError):
            save(self.path, self.entries)


def save(path: Path, entries: list[Entry]) -> None:
    """Write a journal; with no entries left, delete it and its old bytes."""
    if entries:
        _write(path, Record(entries=entries).model_dump_json().encode("utf-8"))
        return
    for file in (path.with_suffix(".old"), path):
        if file.is_file():
            shred_file(file)
    with contextlib.suppress(OSError):
        path.parent.rmdir()  # only if nothing is left in it


def load(data_dir: Path, task_id: str) -> tuple[list[tuple[Path, list[Entry]]], int]:
    """(the journals of one task, newest first; how many could not be read)."""
    folder = folder_of(data_dir, task_id)
    journals, bad = [], 0
    try:
        files = sorted(folder.glob("*.json"), reverse=True)
    except OSError:
        return [], 0
    for path in files:
        try:
            with open(path, "rb") as f:
                raw = f.read(MAX_JOURNAL_BYTES + 1)
            if len(raw) > MAX_JOURNAL_BYTES:
                raise ValueError("too large")
            journals.append((path, list(Record.model_validate_json(raw).entries)))
        except (OSError, ValueError, ValidationError):
            bad += 1
    return journals, bad


def rebase(data_dir: Path, task_id: str, old: Identity, new: Identity) -> None:
    """A file was put back as a new file: the entries that knew it as `old` now mean `new`.
    `OSError` if that cannot be saved (the caller then keeps the entry that says so)."""
    for path, entries in load(data_dir, task_id)[0]:
        changed = False
        for entry in entries:
            if isinstance(entry, Moved | Trashed) and entry.identity == old:
                entry.identity, changed = new, True
            elif isinstance(entry, Replaced) and entry.old_identity == old:
                entry.old_identity, changed = new, True
        if changed:
            save(path, entries)


def old_bytes(journal: Path, entry: Replaced) -> bytes | None:
    """The kept old version, only if it is exactly the bytes the entry names."""
    try:
        with open(journal.with_suffix(".old"), "rb") as f:
            data = f.read(entry.old_size + 1)
    except OSError:
        return None
    return data if sha256(data) == entry.old_sha256 else None


def latest(data_dir: Path) -> str | None:
    """The task that changed something last (`ghost undo` without a task)."""
    newest: tuple[str, str] | None = None
    for name in tasks_with_backups(data_dir):
        with contextlib.suppress(OSError):
            for path in (_root(data_dir) / name).glob("*.json"):
                if newest is None or path.name > newest[0]:
                    newest = (path.name, name)
    return newest[1] if newest else None


def has_changes(data_dir: Path, task_id: str) -> bool:
    return bool(load(data_dir, task_id)[0])


def forget(data_dir: Path, task_id: str) -> bool:
    """Delete the journals of one task ("cli": of the command line). True if there were any.
    Never raises."""
    if not (valid_id(task_id) or task_id == CLI):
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
    """Delete journals older than `KEEP_DAYS` days (when a task starts). Never raises."""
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
