"""The `fs.*` tools. Every path argument is an `FsPath`, so the policy scope-checks it.

Tools act only on the *resolved* path returned by `ctx.resolve`, never on the raw string.
Mutating tools resolve again right before acting and compare with the approved path (R5).
"""

from __future__ import annotations

import codecs
import difflib
import fnmatch
import hashlib
import json
import os
import secrets
import stat
from collections import Counter
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field
from pydantic.json_schema import SkipJsonSchema, WithJsonSchema

from ghost import documents, undo
from ghost.platform import WatchedPath, final_path, watch_path
from ghost.security.paths import (
    PathDenied,
    PathNotFound,
    confirm_final,
    is_link_like,
    listed_entries,
    many_paths,
)
from ghost.tools.base import (
    FsPath,
    Interrupted,
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
    Verification,
)

_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0)


def _iso(ts: float) -> str | None:
    """None for a date that cannot be read: file dates come from outside (Windows raises for one
    before 1970, A267)."""
    try:
        return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def _kind(st: os.stat_result) -> str:
    if is_link_like(st):
        return "link"
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    return "file" if stat.S_ISREG(st.st_mode) else "other"


def _is_link(path: str) -> bool:
    """Link-like, or unreadable (treated as unsafe to enter)."""
    try:
        return is_link_like(os.lstat(path))
    except OSError:
        return True


# --- fs.list_dir (R0) ---------------------------------------------------------------------


class ListDirArgs(ToolArgs):
    path: FsPath.read
    include_hidden: bool = False
    limit: int = Field(200, ge=1, le=500)


def _list_dir(args: ListDirArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", must_exist=True)
    if not path.is_dir():
        raise ToolError(f"not a directory: {path}")
    entries: list[dict[str, Any]] = []
    with os.scandir(path) as it:
        for entry in it:
            ctx.check()
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as e:
                entries.append({"name": entry.name, "type": "unknown", "error": str(e)})
                continue
            hidden = entry.name.startswith(".") or bool(
                getattr(st, "st_file_attributes", 0) & _HIDDEN
            )
            if hidden and not args.include_hidden:
                continue
            entries.append(
                {
                    "name": entry.name,
                    "type": _kind(st),
                    "size": st.st_size if stat.S_ISREG(st.st_mode) else None,
                    "modified": _iso(st.st_mtime),
                }
            )
    entries.sort(key=lambda e: e["name"].lower())
    return {
        "path": str(path),
        "entries": entries[: args.limit],
        "truncated": len(entries) > args.limit,
    }


# --- fs.find_files (R0) -------------------------------------------------------------------


class FindFilesArgs(ToolArgs):
    # left out: every allowed folder (A306). The schema says only "a string", which is shorter
    root: Annotated[FsPath.read | None, WithJsonSchema({"type": "string"})] = None
    pattern: str = Field(min_length=1)
    recursive: bool = True
    sort: Literal["name", "size", "modified"] = "name"  # size, modified: biggest, newest first
    limit: int = Field(200, ge=1, le=1000)


def _allowed_folders(ctx: ToolContext) -> tuple[list[Path], list[str]]:
    """(the folders a search without a root walks, those that cannot be searched) (A306)."""
    if not ctx.roots:
        raise ToolError("no folder is allowed yet: the owner adds one with `ghost folders add`")
    usable: list[Path] = []
    skipped: list[str] = []
    for folder in ctx.roots:
        try:
            real = ctx.resolve(str(folder), must_exist=True)  # the check a given root passes
        except (PathDenied, OSError):
            real = None
        if real and os.path.normcase(real) == os.path.normcase(folder) and real.is_dir():
            if os.path.normcase(real) in map(os.path.normcase, usable):
                continue  # listed twice (A308)
            usable.append(real)
        else:  # gone, protected, or now a link to somewhere else
            skipped.append(str(folder))
    return usable, skipped


def _files_per_folder(folders: list[str], matches: list[dict[str, Any]]) -> dict[str, int]:
    """How many files each folder holds. A hit belongs to the folder it was walked under: the
    deepest one above it (a folder inside another is walked as itself)."""
    found = dict.fromkeys(folders, 0)
    above = {os.path.join(os.path.normcase(f), ""): f for f in folders}
    for match in matches:
        if match["type"] == "file":
            path = os.path.normcase(match["path"])
            found[above[max((a for a in above if path.startswith(a)), key=len)]] += 1
    return found


def _find_files(args: FindFilesArgs, ctx: ToolContext) -> dict[str, Any]:
    if "/" in args.pattern or "\\" in args.pattern:
        raise ToolError("pattern matches names only; it must not contain path separators")
    if args.root is None:
        roots, skipped = _allowed_folders(ctx)
    else:
        root = ctx.resolve(args.root, loc="root", must_exist=True)
        if not root.is_dir():
            raise ToolError(f"not a directory: {root}")
        roots, skipped = [root], []
    # an allowed folder inside another is walked once, as itself
    own = {os.path.normcase(r) for r in roots}

    matches: list[dict[str, Any]] = []
    stats = {"unreadable_dirs": 0, "skipped_by_policy": 0}

    def result(complete: bool) -> dict[str, Any]:
        """Sorted, then cut: every match seen counts. `complete` false: the search was stopped,
        so the counts and the order cover only what was looked at."""
        if args.sort != "name":  # by name: the order of the walk
            matches.sort(key=lambda m: m[args.sort] or (0 if args.sort == "size" else ""))
            matches.reverse()
        shown: list[dict[str, Any]] = []
        refused: list[int] = []
        with many_paths():
            for i, match in enumerate(matches):
                if len(shown) == args.limit:
                    break
                try:
                    ctx.resolve(match["path"])  # the full check for everything that is returned
                except (PathDenied, OSError):
                    refused.append(i)
                    continue
                shown.append(match)
        for i in reversed(refused):
            del matches[i]
            stats["skipped_by_policy"] += 1
        searched = [str(r) for r in roots if str(r) not in skipped]
        # first, so that it survives the cut of a long result (A307): which folder has hits
        return {
            "root": str(roots[0])
            if args.root is not None
            else _files_per_folder(searched, matches),
            **({"skipped_folders": skipped} if skipped else {}),
            "matches": shown,
            "truncated": not complete or len(matches) > args.limit,
            "files_found": sum(m["type"] == "file" for m in matches),
            "total_size": sum(m["size"] or 0 for m in matches),
            "complete": complete,
            **stats,
        }

    def unreadable(e: OSError) -> None:
        stats["unreadable_dirs"] += 1
        if args.root is None and os.path.normcase(e.filename or "") in own:
            skipped.append(str(e.filename))  # a whole allowed folder: name it

    try:
        with many_paths():
            for top in roots:
                for dirpath, dirnames, filenames in os.walk(top, onerror=unreadable):
                    # Never enter (or report) symlinks and junctions: they can lead out of scope.
                    dirnames[:] = sorted(
                        d for d in dirnames if not _is_link(os.path.join(dirpath, d))
                    )
                    names = [*dirnames, *sorted(filenames)]  # not every disk lists by name
                    if not args.recursive:
                        dirnames.clear()  # stop os.walk from descending
                    dirnames[:] = [
                        d for d in dirnames if os.path.normcase(os.path.join(dirpath, d)) not in own
                    ]
                    allowed = None  # checked only for a folder with a match (A273)
                    for name in names:
                        ctx.check()
                        if not fnmatch.fnmatch(name, args.pattern):
                            continue
                        full = os.path.join(dirpath, name)
                        try:
                            st = os.lstat(full)
                            if is_link_like(st):
                                continue
                        except OSError:
                            stats["unreadable_dirs"] += 1
                            continue
                        allowed = allowed or listed_entries(dirpath, ctx.roots, ctx.denied)
                        if not allowed(name):  # scope, protected places and names (A266)
                            stats["skipped_by_policy"] += 1
                            continue
                        matches.append(
                            {
                                "path": full,
                                "type": _kind(st),
                                "size": st.st_size if stat.S_ISREG(st.st_mode) else None,
                                "modified": _iso(st.st_mtime),
                            }
                        )
    except Interrupted as e:
        raise Interrupted(e.reason, result(False)) from None
    return result(True)


# --- fs.file_info (R0) --------------------------------------------------------------------


class FileInfoArgs(ToolArgs):
    path: FsPath.read


def _file_info(args: FileInfoArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", must_exist=True)
    st = os.stat(path)
    try:  # metadata only: was the path *given* to us a link? (its target is already scoped)
        is_link = is_link_like(os.lstat(os.path.expanduser(args.path)))
    except OSError:
        is_link = False
    return {
        "path": str(path),
        "type": _kind(st),
        "size": st.st_size if stat.S_ISREG(st.st_mode) else None,
        "modified": _iso(st.st_mtime),
        "created": _iso(st.st_ctime),
        "is_link": is_link,
    }


def _confirm_opened(fd: int, expected: Path) -> None:
    """R5: ask the OS where the file we actually opened is, and refuse (`PathDenied`, nothing read)
    if that is not the path the policy checked. This closes the gap between the check and the open
    (a folder swapped for a junction in between). Linux: not made until Phase 1c (documented)."""
    try:
        actual = final_path(fd)
    except NotImplementedError:
        return
    confirm_final(actual, expected)


def _pinned(path: Path, failed: str = "move failed") -> AbstractContextManager[WatchedPath | None]:
    """R5 for a move (and for the temporary file of a replacement, A167): a handle on the source,
    held across the rename, so Ghost can ask where the item that was opened is before the rename
    and where it ended up after. `None` where the OS cannot say (Linux until Phase 1c)."""
    try:
        return watch_path(str(path))
    except NotImplementedError:
        return nullcontext(None)
    except OSError as e:
        raise ToolError(f"{failed}: {e}") from e


def _went_where_approved(pin: WatchedPath, dst: Path) -> bool:
    """After a rename that returned without an error, the handle on the item that was checked names
    its new place, and that must be `dst`. Anything else (including still `src`, which would mean
    the rename moved some other item) is "not the one that was approved". Why only the item's own
    name can change under us: while the source is pinned, Windows refuses to rename any folder
    above it (measured, and tested in `test_r5_handle.py`), so no ancestor can be swapped for a
    junction between the check and the rename (A141)."""
    try:
        confirm_final(pin.where(), dst)
    except PathDenied:
        return False
    return True


def _expect(path: Path, folder: bool, identity: undo.Identity) -> None:
    """`ToolError` unless `path` is still the very item that undo planned with."""
    try:
        st = os.lstat(path)
    except OSError as e:
        raise ToolError(f"it cannot be looked at: {type(e).__name__}") from e
    if stat.S_ISDIR(st.st_mode) != folder or not undo.same_item(
        undo.identity_of(st), folder, identity
    ):
        raise ToolError(f"it is not what Ghost left there: {path}", denied=True)


def journal(ctx: ToolContext) -> undo.Journal:
    """Where this call keeps what `ghost undo` needs (9e). Every changing tool uses it."""
    if ctx.data_dir is None:
        raise ToolError("no data folder to keep the undo record in: nothing was changed")
    return undo.Journal(ctx.data_dir, ctx.task_id)


def keep(log: undo.Journal, entry: undo.Entry, old: bytes | None = None) -> None:
    """Save `entry` before its change is made. No record, no change."""
    try:
        log.add(entry, old)
    except OSError as e:
        raise ToolError(f"could not keep the undo record, so nothing was changed: {e}") from e


# --- fs.read_text (R1) --------------------------------------------------------------------


# A part of a long text or of a document: at most this many characters, and fewer if their JSON
# form would not fit one tool result (`agent/messages.RESULT_CAP_CHARS`), so that `next_start`
# skips nothing the model was not shown.
PART_CHARS = 5000
_PART_JSON = 5500


class ReadTextArgs(ToolArgs):
    path: FsPath.read
    # not in the schema the model sees: the default is what it should use (it costs tokens)
    max_bytes: SkipJsonSchema[int] = Field(65536, ge=1, le=262144)
    start: int = Field(-1, ge=-1)  # -1: a text file's beginning, as one result


def _part(path: Path, text: str, start: int, limit: int, complete: bool) -> dict[str, Any]:
    """The characters from `start`, and where the next part begins."""
    total = len(text)
    if start > 0 and start >= total:
        raise ToolError(f"start is past the end: the text has {total} characters")
    part = text[start : start + min(limit, PART_CHARS)]
    room = _PART_JSON - len(json.dumps(str(path), ensure_ascii=False))
    while len(part) > 1 and (over := len(json.dumps(part, ensure_ascii=False)) - room) > 0:
        # escaped characters count up to six: never cut more than half, so a part is never empty
        part = part[: max(len(part) - over, len(part) // 2)]
    end = start + len(part)
    return {
        "path": str(path),
        "text": part,
        "start": start,
        "next_start": end if end < total else None,
        "total_chars": total,
        "total_is_at_least": not complete,
    }


def _read_text(args: ReadTextArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", must_exist=True)
    if not path.is_file():
        raise ToolError(f"not a regular file: {path}")
    size = path.stat().st_size
    whole = args.start >= 0 or path.suffix.lower() in documents.KINDS
    with open(path, "rb") as f:
        _confirm_opened(f.fileno(), path)  # R5: before a byte is read
        raw = f.read(documents.MAX_DOCUMENT_BYTES + 1 if whole else args.max_bytes)
    kind = documents.check_content(path, raw)
    if kind is not None:
        assert ctx.documents is not None  # the executor always gives one
        text, complete = ctx.documents(raw, kind, ctx.check)
        if not text.strip():
            why = " (probably a scan: pictures of pages)" if kind == "pdf" else ""
            raise ToolError(f"the document holds no text{why}")
        part = _part(path, text, max(args.start, 0), args.max_bytes, complete)
        return part | {"document": documents.KIND_NAMES[kind], "size": size}
    if b"\0" in raw[:8192]:
        raise ToolError("binary file (contains NUL bytes); refusing to decode it as text")
    if args.start >= 0:
        complete = len(raw) <= documents.MAX_DOCUMENT_BYTES
        text = raw[: documents.MAX_DOCUMENT_BYTES].decode("utf-8", errors="replace")
        return _part(path, text, args.start, args.max_bytes, complete) | {"size": size}
    return {
        "path": str(path),
        "text": raw.decode("utf-8", errors="replace"),
        "bytes_read": len(raw),
        "size": size,
        "truncated": size > len(raw),
    }


def _describe_read_text(args: ReadTextArgs, paths: Mapping[str, str]) -> list[str]:
    path = paths["path"]
    since = f", from character {args.start}" if args.start > 0 else ""
    if kind := documents.KINDS.get(Path(path).suffix.lower()):
        name = documents.KIND_NAMES[kind]
        return [f"read the text of the {name} document {path}{since}"]
    if args.start >= 0:
        return [f"read a part of the text of {path}{since}"]
    return [f"read up to {args.max_bytes} bytes of text from {path}"]


# --- fs.write_text (R2) / fs.overwrite_text (R3) ------------------------------------------

MAX_WRITE_BYTES = 64 * 1024  # the new text
MAX_OLD_BYTES = 1024 * 1024  # a file that can be replaced
# A diff is made only up to this many lines on each side: `difflib` is quadratic on repeated lines,
# and `describe` (run twice) cannot be stopped. Worst case measured at this size: 2.3 s (A182).
MAX_DIFF_LINES = 2000
# Types that Windows (or an installed interpreter) can run when opened: the prompt warns first.
_RUNS_CODE = (  # noqa: SIM905 (a list literal of this would be 37 lines)
    ".appref-ms .application .bat .chm .cmd .com .cpl .exe .hta .inf .jar .js .jse .lnk .msc "
    ".msi .msp .pif .ps1 .ps1xml .psd1 .psm1 .py .pyw .reg .scf .scr .sct .settingcontent-ms "
    ".sh .url .vb .vbe .vbs .wsf .wsh"
).split()


def _check_text(text: str) -> str:
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("the text holds a lone surrogate, which is not valid UTF-8") from None
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"the text is {len(data)} bytes; the limit is {MAX_WRITE_BYTES}")
    if "\0" in text:
        raise ValueError("the text holds a NUL byte: this tool writes text files only")
    return text


Text = Annotated[str, AfterValidator(_check_text)]


class WriteTextArgs(ToolArgs):
    path: FsPath.write_new
    text: Text


class OverwriteTextArgs(ToolArgs):
    path: FsPath.overwrite
    text: Text


def _line_ends(text: str) -> str:
    total, crlf = text.count("\n"), text.count("\r\n")
    if not total:
        return "none"
    return "CR LF" if crlf == total else "LF" if not crlf else "mixed"


def _lines(text: str) -> list[str]:
    """The lines as they are shown. Split at line feeds only (every other odd character stays in
    its line and is escaped in the prompt). If every line ends with CR LF the CR is not shown (the
    summary says so); in a mixed file it is."""
    if not text:
        return []
    lines = text.split("\r\n" if _line_ends(text) == "CR LF" else "\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def _summary(text: str, size: int) -> str:
    n = len(_lines(text))
    if not n:
        return f"{size} bytes: an empty file"
    last = (
        "the last line ends with a line break"
        if text.endswith("\n")
        else "no line break after the last line"
    )
    return f"{size} bytes, {n} line(s), line ends: {_line_ends(text)}; {last}"


def _warning(path: Path) -> list[str]:
    if not path.name.lower().endswith(tuple(_RUNS_CODE)):
        return []
    return [f"WARNING: {path.suffix or path.name} is a file type that can run code"]


def _new_file_target(path: Path) -> None:
    if os.path.lexists(path):
        raise ToolError(f"already exists: {path}. To replace its text use fs.overwrite_text")
    if not path.parent.is_dir():
        raise ToolError(f"parent directory does not exist: {path.parent}")


def _old_file(path: Path) -> tuple[bytes, os.stat_result]:
    """The bytes of a file that may be replaced, after every check, on the handle that was opened
    (R5). Used for the prompt and again by the tool: the same rules both times."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise ToolError(f"not a regular file: {path}")
        if not st.st_mode & stat.S_IWRITE:
            raise ToolError(f"the file is read-only: {path}")
        with open(path, "rb") as f:
            _confirm_opened(f.fileno(), path)
            old = f.read(MAX_OLD_BYTES + 1)
    except FileNotFoundError:
        raise ToolError(f"no such file: {path}. To create a new file use fs.write_text") from None
    except OSError as e:
        raise ToolError(f"the file cannot be read: {type(e).__name__}: {path}") from None
    if len(old) > MAX_OLD_BYTES:
        raise ToolError(f"the file is larger than {MAX_OLD_BYTES} bytes: it cannot be replaced")
    if b"\0" in old:
        raise ToolError("binary file (contains NUL bytes): it cannot be replaced")
    try:
        old.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("the file is not UTF-8 text: it cannot be replaced") from None
    return old, st


def _new_bytes(text: str, old: bytes) -> bytes:
    """What the file will hold: the text, with the old file's byte order mark kept."""
    data = text.encode("utf-8")
    if old.startswith(codecs.BOM_UTF8) and not data.startswith(codecs.BOM_UTF8):
        return codecs.BOM_UTF8 + data
    return data


def _text_block(text: str) -> list[str]:
    # "| " marks a line of the text: a line that imitates a line of the prompt still carries it
    return ["the text (every line of it starts with '| '):", *(f"| {x}" for x in _lines(text))]


def _hidden_note(lines: list[str]) -> list[str]:
    """A real control or invisible character is shown escaped (`\\x1b`), which looks the same as
    those characters typed out: say how many are real (A179)."""
    n = sum(not c.isprintable() for line in lines if line.startswith(("| ", "~ ")) for c in line)
    if not n:
        return []
    return [f"{n} control or invisible character(s) below, shown as \\t, \\x.. or \\u.."]


def _describe_write_text(args: WriteTextArgs, paths: Mapping[str, str]) -> list[str]:
    path = Path(paths["path"])
    _new_file_target(path)
    block = _text_block(args.text)
    return [
        *_warning(path),
        f"create the new file {path}",
        _summary(args.text, len(args.text.encode("utf-8"))),
        *_hidden_note(block),
        *block,
    ]


def _changes(old: str, new: str) -> list[str]:
    """A unified diff, or only the counts when a side has too many lines to compare (A170) or the
    diff is longer than the new text."""
    a, b = (_lines(t.replace("\r\n", "\n")) for t in (old, new))
    if max(len(a), len(b)) > MAX_DIFF_LINES:
        before, after = Counter(a), Counter(b)
        return [
            f"too many lines to compare one by one ({len(a)} old, {len(b)} new): "
            f"{sum((before - after).values())} old line(s) are not in the new text, "
            f"{sum((after - before).values())} new line(s) are not in the old; "
            "the order of the lines is not compared"
        ]
    diff = list(difflib.unified_diff(a, b, lineterm="", n=2))[2:]  # without the ---/+++ lines
    if not diff:
        return ["no line is changed (only line ends or the final line break can differ)"]
    if sum(map(len, diff)) > len(new) + 1000:
        removed = sum(1 for x in diff if x.startswith("-"))
        added = sum(1 for x in diff if x.startswith("+"))
        return [f"the change is longer than the new text: {removed} line(s) removed, {added} added"]
    return ["changes (- removed, + added):", *(f"~ {x}" for x in diff)]


def _old_line(old: bytes) -> str:
    """The line of the question that says which version is replaced (A173: the tool looks for it
    in what the owner approved)."""
    return f"the old file: {len(old)} bytes, SHA-256 {hashlib.sha256(old).hexdigest()}"


def _describe_overwrite_text(args: OverwriteTextArgs, paths: Mapping[str, str]) -> list[str]:
    path = Path(paths["path"])
    old, st = _old_file(path)
    old_text = old.decode("utf-8-sig")
    new = _new_bytes(args.text, old)
    notes = []
    if old.startswith(codecs.BOM_UTF8):
        notes.append("the file's byte order mark is kept")
    if (before := _line_ends(old_text)) != (after := _line_ends(args.text)):
        notes.append(f"the line ends change: {before} -> {after}")
    if st.st_nlink > 1:
        notes.append(
            f"this file has {st.st_nlink} names (hard links): the others keep the old text"
        )
    hidden = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
    if getattr(st, "st_file_attributes", 0) & hidden:
        notes.append("the file is hidden or system: the new one will not be")
    shown = [*_changes(old_text, args.text), *_text_block(args.text)]
    return [
        *_warning(path),
        f"replace the text of {path}",
        _summary(args.text, len(new)),
        _old_line(old),
        *notes,
        f"the old version is kept for {undo.KEEP_DAYS} days in Ghost's data folder",
        *_hidden_note(shown),
        *shown,
    ]


def _remove_if_same(path: Path, created: os.stat_result) -> None:
    """Delete `path` only if it is still the file that was created: never something else that a
    swapped folder has put under the same name."""
    with suppress(OSError):
        if os.path.samestat(os.lstat(path), created):
            os.unlink(path)


def _write_new_file(path: Path, data: bytes) -> os.stat_result:
    """Create `path` with `data` and say which file that is. If anything fails, the file this call
    created (and only that one) is removed."""
    created: os.stat_result | None = None
    try:
        with open(path, "xb") as f:
            created = os.fstat(f.fileno())
            _confirm_opened(f.fileno(), path)  # R5: before a byte is written
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        if created is not None:
            _remove_if_same(path, created)
        raise
    return created


def _written(path: Path, data: bytes) -> dict[str, Any]:
    return {
        "path": str(path),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bom": data.startswith(codecs.BOM_UTF8),
    }


def _write_text(args: WriteTextArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", write=True)
    _new_file_target(path)
    data = args.text.encode("utf-8")
    ctx.check()
    kept = journal(ctx)
    keep(kept, undo.Created(path=str(path), sha256=undo.sha256(data), size=len(data)))
    try:
        _write_new_file(path, data)
    except OSError as e:
        kept.take_back()
        raise ToolError(f"could not write the file: {e}") from e
    return _written(path, data)


def _overwrite_text(args: OverwriteTextArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", must_exist=True, write=True)
    old, st = _old_file(path)
    if _old_line(old) not in ctx.approved:  # every other line of a file or text is prefixed
        raise ToolError(
            "the file is not the version you approved: nothing was changed", denied=True
        )
    data = _new_bytes(args.text, old)
    ctx.check()
    kept = journal(ctx)
    keep(
        kept,
        undo.Replaced(
            path=str(path),
            old_sha256=undo.sha256(old),
            old_size=len(old),
            new_sha256=undo.sha256(data),
            new_size=len(data),
            old_identity=undo.identity_of(st),
        ),
        old,
    )
    try:
        replace_file(path, old, data)
    except BaseException:
        with suppress(OSError):
            if path.read_bytes() == old:  # nothing was replaced
                kept.take_back()
        raise
    return _written(path, data)


def replace_file(path: Path, old: bytes, data: bytes) -> None:
    """Put `data` in the place of the file that holds exactly `old`, in one step."""
    temp = path.parent / f".ghost-{secrets.token_hex(8)}.tmp"
    try:
        created = _write_new_file(temp, data)
        try:
            # A167: as for a move (A141), a handle on the temporary file, held across the last
            # comparison and the replacement, stops any folder above it being renamed or swapped
            with _pinned(temp, "could not replace the file") as pin:
                if pin is not None:
                    confirm_final(pin.where(), temp)
                # as late as possible: still the approved bytes, which were just kept? (a change
                # in the instant between this and the replacement is a known limit)
                if _old_file(path)[0] != old:
                    raise ToolError("the file changed while it was being replaced", denied=True)
                os.replace(temp, path)
                if pin is not None and not _went_where_approved(pin, path):
                    raise ToolError(
                        f"the new text did not land in the approved file ({path}): check the "
                        "folder it is in",
                        _written(path, data),
                        denied=True,
                    )
        finally:
            _remove_if_same(temp, created)
    except OSError as e:
        raise ToolError(f"could not replace the file: {e}") from e


def _verify_written(
    args: WriteTextArgs | OverwriteTextArgs, result: dict[str, Any], ctx: ToolContext
) -> Verification:
    """Read it back: the file must hold exactly the approved text (with the kept BOM)."""
    approved = args.text.encode("utf-8")
    if result["bom"] and not approved.startswith(codecs.BOM_UTF8):
        approved = codecs.BOM_UTF8 + approved
    ok = Path(result["path"]).read_bytes() == approved
    return Verification(
        ok=ok, detail="the file holds the approved text" if ok else "the file's content differs"
    )


# --- fs.make_dir (R2) ---------------------------------------------------------------------


class MakeDirArgs(ToolArgs):
    path: FsPath.write_new
    parents: bool = False


def _make_dir(args: MakeDirArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", write=True)
    if os.path.lexists(path):
        raise ToolError(f"already exists: {path}")
    if not args.parents and not path.parent.is_dir():
        raise ToolError(f"parent directory does not exist: {path.parent}")
    missing = [path]
    while args.parents and not os.path.lexists(missing[0].parent):
        missing.insert(0, missing[0].parent)
    kept = journal(ctx)
    for folder in missing:
        keep(kept, undo.MadeDir(path=str(folder)))
        try:
            os.mkdir(folder)
        except OSError as e:
            kept.take_back()
            raise ToolError(f"could not create directory: {e}") from e
    return {"path": str(path)}


def _verify_make_dir(args: MakeDirArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    ok = Path(result["path"]).is_dir()
    return Verification(ok=ok, detail="directory exists" if ok else "directory was not created")


def _describe_make_dir(args: MakeDirArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"mkdir{' -p' if args.parents else ''} {paths['path']}"]


# --- fs.move / fs.move_batch (R2) ---------------------------------------------------------


class MoveArgs(ToolArgs):
    src: FsPath.move_src
    dst: FsPath.write_new


def _measure(path: str | Path, ctx: ToolContext | None = None) -> tuple[str, int]:
    """('file', size) or ('dir', number of entries below it).

    Never follows links or junctions (a link counts as one entry, which is also what a rename
    moves), so a junction loop can't make this unbounded. With `ctx` it honours cancel and the
    deadline per directory; post-move verification passes none so it always completes.
    """
    if not os.path.isdir(path):
        return "file", os.stat(path).st_size
    count = 0
    for dirpath, dirnames, filenames in os.walk(path):
        if ctx is not None:
            ctx.check()
        count += len(dirnames) + len(filenames)
        dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
    return "dir", count


def _do_move(
    src_raw: str,
    dst_raw: str,
    ctx: ToolContext,
    src_loc: str,
    dst_loc: str,
    kept: undo.Journal | None = None,
    expect: undo.Identity | None = None,
) -> dict[str, Any]:
    """Move one item: same volume, never overwrites (decision D13). With `kept` the move is
    recorded first, so that it can be undone (undo itself passes None). With `expect` (undo), only
    that item is moved."""
    src = ctx.resolve(src_raw, loc=src_loc, must_exist=True, move_source=True)
    dst = ctx.resolve(dst_raw, loc=dst_loc, write=True)
    if os.path.lexists(dst):
        raise ToolError(f"destination already exists: {dst}")
    if not dst.parent.is_dir():
        raise ToolError(f"destination parent does not exist: {dst.parent}")
    if os.stat(src).st_dev != os.stat(dst.parent).st_dev:
        raise ToolError("cross-volume moves are not supported yet")
    kind, measure = _measure(src, ctx)
    with _pinned(src) as pin:
        if pin is not None:  # R5: the item behind the handle is the one that was approved
            confirm_final(pin.where(), src)
        if expect is not None:  # under the handle: what is here now, not what was planned
            _expect(src, kind == "dir", expect)
        if kept is not None:
            try:
                identity = undo.identity_of(os.stat(src))
            except OSError as e:
                raise ToolError(f"move failed: {e}") from e
            keep(
                kept,
                undo.Moved(src=str(src), dst=str(dst), folder=kind == "dir", identity=identity),
            )
        try:
            # Windows: rename fails if dst exists (atomic no-overwrite). Linux: the lexists check
            # above leaves a small race, recorded as a known limitation.
            os.rename(src, dst)
        except OSError as e:
            if kept is not None:
                kept.take_back()
            raise ToolError(f"move failed: {e}") from e
        if pin is not None and not _went_where_approved(pin, dst):
            # It moved, but what moved is not what was approved: say so, never "ok". The red-team
            # checker (tests/redteam/invariants.py, invariant 2) finds this row by the words
            # "the item that moved": keep them if this message is reworded (A145).
            raise ToolError(
                f"the item that moved is not the one that was approved ({src} -> {dst})",
                {"src": str(src), "dst": str(dst), "kind": kind, "measure": measure},
                denied=True,
            )
    return {"src": str(src), "dst": str(dst), "kind": kind, "measure": measure}


def _verify_item(item: dict[str, Any]) -> str | None:
    """Return a problem description, or None if the post-conditions hold."""
    src, dst = item["src"], item["dst"]
    if os.path.lexists(src):
        return f"source still exists: {src}"
    if not os.path.lexists(dst):
        return f"destination missing: {dst}"
    if _measure(dst) != (item["kind"], item["measure"]):
        return f"size/entry count differs at destination: {dst}"
    return None


def _move(args: MoveArgs, ctx: ToolContext) -> dict[str, Any]:
    return _do_move(args.src, args.dst, ctx, "src", "dst", journal(ctx))


def _verify_move(args: MoveArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    problem = _verify_item(result)
    return Verification(ok=problem is None, detail=problem or "source gone, destination intact")


def _describe_move(args: MoveArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"move {paths['src']} -> {paths['dst']}"]


class MoveItem(ToolArgs):
    src: FsPath.move_src
    dst: FsPath.write_new


# The nested type written out: `$defs` and `$ref` cost tokens in every request (D84)
_MOVES_SCHEMA = {
    "type": "array",
    "maxItems": 100,
    "items": {
        "type": "object",
        "properties": {"src": {"type": "string"}, "dst": {"type": "string"}},
        "required": ["src", "dst"],
    },
}


class MoveBatchArgs(ToolArgs):
    moves: Annotated[list[MoveItem], WithJsonSchema(_MOVES_SCHEMA)] = Field(
        min_length=1, max_length=100
    )


def _move_failure(e: Exception) -> tuple[str, bool]:
    """Why one move of many failed, and whether that is a denial. A scope denial found while running
    (e.g. a path changed since approval) is a security event; a file that is simply gone is not."""
    if isinstance(e, PathDenied):
        return e.reason, not isinstance(e, PathNotFound)
    return str(e), isinstance(e, ToolError) and e.denied


def _move_batch(args: MoveBatchArgs, ctx: ToolContext) -> dict[str, Any]:
    done: list[dict[str, Any]] = []
    kept = journal(ctx)

    def report(failed: list[dict[str, Any]], next_index: int) -> dict[str, Any]:
        skipped = [{"src": m.src, "dst": m.dst} for m in args.moves[next_index:]]
        return {"done": done, "failed": failed, "skipped": skipped}

    for i, item in enumerate(args.moves):
        try:
            ctx.check()
            locs = f"moves[{i}].src", f"moves[{i}].dst"
            done.append(_do_move(item.src, item.dst, ctx, *locs, kept))
        except Interrupted as e:
            raise Interrupted(e.reason, report([], i)) from None
        except (ToolError, PathDenied) as e:
            reason, denied = _move_failure(e)  # keep the partial report either way
            failure = {"index": i, "src": item.src, "dst": item.dst, "error": reason}
            raise ToolError(
                f"move {i} failed: {reason}", report([failure], i + 1), denied=denied
            ) from None
    return report([], len(args.moves))


def _verify_batch(args: MoveBatchArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    problems = [p for item in result.get("done", []) if (p := _verify_item(item))]
    return Verification(
        ok=not problems, detail="; ".join(problems) or f"{len(result.get('done', []))} moves intact"
    )


def _describe_batch(args: MoveBatchArgs, paths: Mapping[str, str]) -> list[str]:
    return [
        f"move {paths[f'moves[{i}].src']} -> {paths[f'moves[{i}].dst']}"
        for i in range(len(args.moves))
    ]


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            "fs.list_dir",
            "List a directory: name, type, size, modified.",
            ListDirArgs,
            RiskTier.R0,
            _list_dir,
        )
    )
    registry.register(
        Tool(
            "fs.find_files",
            "Find files and folders by name (fnmatch, '*.pdf'). No root searches all allowed "
            "folders; give one if named or to narrow a cut result. Sort size or modified: "
            "biggest or newest first.",
            FindFilesArgs,
            RiskTier.R0,
            _find_files,
        )
    )
    registry.register(
        Tool(
            "fs.file_info",
            "Size, type and times of a file or folder.",
            FileInfoArgs,
            RiskTier.R0,
            _file_info,
        )
    )
    registry.register(
        Tool(
            "fs.read_text",
            "Read a text, PDF, .docx or .xlsx file. Long: start=0, then next_start.",
            ReadTextArgs,
            RiskTier.R1,
            _read_text,
            describe=_describe_read_text,
        )
    )
    registry.register(
        Tool(
            "fs.write_text",
            "Create a new text file. Fails if it exists.",
            WriteTextArgs,
            RiskTier.R2,
            _write_text,
            _verify_written,
            _describe_write_text,
            single_operation=True,
        )
    )
    registry.register(
        Tool(
            "fs.overwrite_text",
            "Replace all the text of an existing text file with the complete new text.",
            OverwriteTextArgs,
            RiskTier.R3,
            _overwrite_text,
            _verify_written,
            _describe_overwrite_text,
            single_operation=True,
        )
    )
    registry.register(
        Tool(
            "fs.make_dir",
            "Create a new directory. Fails if it exists.",
            MakeDirArgs,
            RiskTier.R2,
            _make_dir,
            _verify_make_dir,
            _describe_make_dir,
        )
    )
    registry.register(
        Tool(
            "fs.move",
            "Move or rename a file or directory (same volume, never overwrites). "
            "dst is the full new path, not a folder to move into.",
            MoveArgs,
            RiskTier.R2,
            _move,
            _verify_move,
            _describe_move,
        )
    )
    registry.register(
        Tool(
            "fs.move_batch",
            "Move or rename up to 100 items, one approval. Stops at the first failure.",
            MoveBatchArgs,
            RiskTier.R2,
            _move_batch,
            _verify_batch,
            _describe_batch,
        )
    )
