"""The folders Ghost may use: `GHOST_ALLOWED_ROOTS` plus the ones the owner added (D64).

The added ones are in `data/folders.json`. Only the owner changes it, from the console
(`ghost folders`) or the page's Settings. No tool does: the data folder is off limits to every tool
and nothing in the registry imports this module. The file is read again when a task starts, and
every entry is judged again then: a damaged file, a refused or missing folder, or one that has
become a link means **less** access, with a note, never more and never a crash.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ghost.config import Settings
from ghost.platform import KNOWN_FOLDER_NAMES, known_folder
from ghost.security.paths import PathDenied, check_raw, credential_dirs, project_dir
from ghost.storage import AuditLog

FILE = "folders.json"
MAX_FOLDERS = 20
_SECRET_DIRS = {".ssh", ".aws", ".gnupg"}
# Windows' own folders at the top of a drive (A178)
_DRIVE_SYSTEM = {"$recycle.bin", "system volume information", "recovery"}


class FolderError(Exception):
    """The folder cannot be added or removed. The message is safe to show."""


class _Stored(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    folders: list[str] = Field(max_length=MAX_FOLDERS)


def read(data_dir: Path) -> tuple[list[str], str | None]:
    """(the entries, a warning). A file that cannot be read or is damaged holds nothing."""
    path = data_dir / FILE
    try:
        raw = path.read_bytes()
        return _Stored.model_validate_json(raw).folders, None
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError):
        return [], f"{path} is damaged or unreadable: no added folder is used"


def _listed(data_dir: Path) -> list[str]:
    """The entries, before a change. A damaged file is never written over (A176): what it held
    would be lost without a word."""
    listed, warning = read(data_dir)
    if warning:
        raise FolderError(f"{warning}. Nothing was changed: repair or delete that file first")
    return listed


def _write(data_dir: Path, folders: list[str]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    temp = data_dir / f"{FILE}.{secrets.token_hex(4)}.tmp"
    try:
        with open(temp, "x", encoding="utf-8") as f:
            f.write(_Stored(folders=folders).model_dump_json(indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, data_dir / FILE)
    finally:
        temp.unlink(missing_ok=True)


def _key(path: str | Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(path)))


def _refusal(real: Path, data_dir: Path) -> str | None:
    """Why this resolved folder may never be added, or None."""
    key = _key(real)
    if key.parent == key:
        return "a whole drive"
    if _key(Path.home()).is_relative_to(key):
        return "your user profile folder, or one above it"
    env = os.environ
    system = [
        env.get(name)
        for name in (
            "SystemRoot",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "ProgramW6432",
            "ProgramData",
            "APPDATA",
            "LOCALAPPDATA",
        )
    ]
    # the Linux ones are not absolute paths on Windows, so they count on Linux only
    system += [str(Path.home() / "AppData"), "/etc", "/usr", "/boot", "/proc", "/sys", "/dev"]
    for tree in (Path(t) for t in system if t):
        if tree.is_absolute() and (
            key.is_relative_to(_key(tree)) or _key(tree).is_relative_to(key)
        ):
            return f"a system or program data folder ({tree.name})"
    for own in (project_dir(), data_dir):
        if key.is_relative_to(_key(own)) or _key(own).is_relative_to(key):
            return "Ghost's own program or data folder, or one above it"
    if any(p in _SECRET_DIRS for p in key.parts) or any(
        key.is_relative_to(_key(c)) for c in credential_dirs()
    ):
        return "a folder that holds passwords or keys"
    if len(key.parts) > 1 and key.parts[1].lower() in _DRIVE_SYSTEM:
        return "a Windows system folder"
    profiles = _key(Path.home().parent)  # every profile, not only yours
    if key.is_relative_to(profiles):
        inside = key.relative_to(profiles).parts
        if len(inside) > 1 and inside[1].lower() == "appdata":
            return "a program data folder (AppData)"
    home = _key(Path.home())
    if key.is_relative_to(home) and key.relative_to(home).parts[0].startswith("."):
        return "a program's settings folder (its name starts with a dot)"
    return None


def check(raw: str, data_dir: Path) -> Path:
    """The real folder `raw` names, if it may be added. Links and junctions are resolved first
    and the real place is judged."""
    try:
        expanded = check_raw(raw)
        real = Path(os.path.realpath(expanded))
        check_raw(str(real))  # a mapped network drive resolves to a \\server path
    except PathDenied as e:
        raise FolderError(e.reason) from None
    if not real.is_dir():
        raise FolderError("not an existing folder")
    if why := _refusal(real, data_dir):
        raise FolderError(f"not allowed: {why}")
    return real


def effective(settings: Settings) -> tuple[list[tuple[Path, str]], list[str]]:
    """([(folder, "env" or "added")], notes): what Ghost may use now, and what was skipped."""
    roots = [(root, "env") for root in settings.allowed_roots]
    seen = {_key(root) for root in settings.allowed_roots}
    listed, warning = read(settings.data_dir)
    notes = [warning] if warning else []
    for raw in listed:
        try:
            real = check(raw, settings.data_dir)
            if os.path.normcase(str(real)) != os.path.normcase(raw):
                raise FolderError("it is now a link to another place")
        except FolderError as e:
            notes.append(f"the added folder {raw} is not used: {e}")
            continue
        if _key(real) not in seen:
            seen.add(_key(real))
            roots.append((real, "added"))
    return roots, notes


_NAMED_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_QUOTES = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}


def _within(text: str, roots: Iterable[str]) -> bool:
    """Does `text` start with one of the folders (and not with a longer name, `ghost` in
    `ghost-9b`)?"""

    def flat(s: str) -> str:
        return re.sub(r"[\\/]+", r"\\", s).casefold()

    text = flat(text)
    for root in (flat(str(r)).rstrip("\\") for r in roots):
        if text.startswith(root) and not re.match(r"[\w$~-]|\.\w", text[len(root) :]):
            return True
    return False


def named_outside(task: str, roots: Iterable[str]) -> str | None:
    """The first Windows path in the owner's request that is in none of the folders, or None.

    Help, not a wall (A203, D70): the model, refused there, would sometimes write to another folder
    instead, so such a task is not started. The policy still judges every path of every call.
    ponytail: absolute drive paths only; "my Downloads folder" is left to the model.
    """
    roots = list(roots)
    for found in _NAMED_PATH.finditer(task):
        rest = task[found.start() :]
        close = _QUOTES.get(task[found.start() - 1]) if found.start() else None
        end = rest.find(close) if close else -1
        if end > 0:
            path = rest[:end]
        else:  # not quoted: up to a space, without the end of the sentence
            path = re.split(r"[\s\"'`<>|]", rest, maxsplit=1)[0].rstrip(".,;:!?)]}")
        # a folder may be named through a link; the list holds the real place
        if not (_within(rest, roots) or _within(os.path.realpath(path), roots)):
            return path[:300]
    return None


def resolve_new(settings: Settings, raw: str) -> Path:
    """What adding `raw` (a path, or downloads / documents / desktop) would add."""
    if (name := raw.strip().lower()) in KNOWN_FOLDER_NAMES:
        try:
            raw = str(known_folder(name))
        except (NotImplementedError, OSError) as e:
            raise FolderError(str(e)) from None
    real = check(raw, settings.data_dir)
    if any(_key(root) == _key(real) for root, _ in effective(settings)[0]):
        raise FolderError(f"already allowed: {real}")
    if len(_listed(settings.data_dir)) >= MAX_FOLDERS:
        raise FolderError(f"at most {MAX_FOLDERS} folders can be added: remove one first")
    return real


def _change(
    settings: Settings, audit: AuditLog, caller: str, tool: str, folder: str, new: list[str]
) -> None:
    """One audit row per change, written before it (like a tool call, but of no task)."""
    try:
        row = audit.record(
            caller=caller,
            tool=tool,
            args_json=json.dumps({"path": folder}),
            approved=1,
            status="started",
        )
    except sqlite3.Error as e:
        raise FolderError(f"the audit log is unavailable, so nothing was changed: {e}") from None
    try:
        _write(settings.data_dir, new)
    except OSError as e:
        audit.update(row, status="error", error=f"{type(e).__name__}: {e}")
        raise FolderError(f"could not save the list of folders: {e}") from None
    audit.update(row, status="ok")


def add(settings: Settings, shown: str, audit: AuditLog, *, caller: str) -> Path:
    """Add the folder `shown`: the result of `resolve_new`, which the owner saw and said yes to.
    Resolved and judged again here; if it now leads elsewhere, nothing is added (A174)."""
    real = resolve_new(settings, shown)
    if str(real) != shown:
        raise FolderError("the folder changed: add it again")
    listed = _listed(settings.data_dir)
    _change(settings, audit, caller, "folders.add", str(real), [*listed, str(real)])
    return real


def remove(settings: Settings, raw: str, audit: AuditLog, *, caller: str) -> str:
    """Remove an added folder (also one that no longer exists)."""
    listed = _listed(settings.data_dir)
    same = {os.path.normcase(raw), os.path.normcase(os.path.realpath(os.path.expanduser(raw)))}
    keep = [f for f in listed if os.path.normcase(f) not in same]
    if len(keep) == len(listed):
        if any(os.path.normcase(str(r)) in same for r in settings.allowed_roots):
            raise FolderError("that folder comes from GHOST_ALLOWED_ROOTS (.env): remove it there")
        raise FolderError("that folder is not in the list of added folders")
    _change(settings, audit, caller, "folders.remove", raw, keep)
    return raw
