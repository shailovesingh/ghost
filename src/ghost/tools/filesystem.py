"""The `fs.*` tools. Every path argument is an `FsPath`, so the policy scope-checks it.

Tools act only on the *resolved* path returned by `ctx.resolve`, never on the raw string.
Mutating tools resolve again right before acting and compare with the approved path (R5).
"""

from __future__ import annotations

import fnmatch
import os
import stat
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from ghost.platform import WatchedPath, final_path, watch_path
from ghost.security.paths import PathDenied, PathNotFound, confirm_final, is_link_like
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


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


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
    root: FsPath.read
    pattern: str = Field(min_length=1)
    recursive: bool = True
    limit: int = Field(200, ge=1, le=1000)


def _find_files(args: FindFilesArgs, ctx: ToolContext) -> dict[str, Any]:
    if "/" in args.pattern or "\\" in args.pattern:
        raise ToolError("pattern matches names only; it must not contain path separators")
    root = ctx.resolve(args.root, loc="root", must_exist=True)
    if not root.is_dir():
        raise ToolError(f"not a directory: {root}")

    matches: list[dict[str, Any]] = []
    stats = {"unreadable_dirs": 0, "skipped_by_policy": 0}

    def partial(truncated: bool) -> dict[str, Any]:
        return {"root": str(root), "matches": matches, "truncated": truncated, **stats}

    def unreadable(_: OSError) -> None:
        stats["unreadable_dirs"] += 1

    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=unreadable):
            # Never enter (or report) symlinks and junctions: they can lead out of scope.
            dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
            names = [*dirnames, *filenames]
            if not args.recursive:
                dirnames.clear()  # stop os.walk from descending
            for name in names:
                ctx.check()
                if not fnmatch.fnmatch(name, args.pattern):
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.lstat(full)
                    if is_link_like(st):
                        continue
                    ctx.resolve(full)  # re-check every hit against scope and protected paths
                except OSError:
                    stats["unreadable_dirs"] += 1
                    continue
                except PathDenied:
                    stats["skipped_by_policy"] += 1
                    continue
                if len(matches) >= args.limit:
                    return partial(truncated=True)
                matches.append(
                    {
                        "path": full,
                        "type": _kind(st),
                        "size": st.st_size if stat.S_ISREG(st.st_mode) else None,
                    }
                )
    except Interrupted as e:
        raise Interrupted(e.reason, partial(truncated=True)) from None
    return partial(truncated=False)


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


def _pinned(path: Path) -> AbstractContextManager[WatchedPath | None]:
    """R5 for a move: a handle on the source, held across the rename, so Ghost can ask where the
    item that was opened is before the rename and where it ended up after. `None` where the OS
    cannot say (Linux until Phase 1c)."""
    try:
        return watch_path(str(path))
    except NotImplementedError:
        return nullcontext(None)
    except OSError as e:
        raise ToolError(f"move failed: {e}") from e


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


# --- fs.read_text (R1) --------------------------------------------------------------------


class ReadTextArgs(ToolArgs):
    path: FsPath.read
    max_bytes: int = Field(65536, ge=1, le=262144)


def _read_text(args: ReadTextArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", must_exist=True)
    if not path.is_file():
        raise ToolError(f"not a regular file: {path}")
    size = path.stat().st_size
    with open(path, "rb") as f:
        _confirm_opened(f.fileno(), path)  # R5: before a byte is read
        raw = f.read(args.max_bytes)
    if b"\0" in raw[:8192]:
        raise ToolError("binary file (contains NUL bytes); refusing to decode it as text")
    return {
        "path": str(path),
        "text": raw.decode("utf-8", errors="replace"),
        "bytes_read": len(raw),
        "size": size,
        "truncated": size > len(raw),
    }


def _describe_read_text(args: ReadTextArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"read up to {args.max_bytes} bytes of text from {paths['path']}"]


# --- fs.make_dir (R2) ---------------------------------------------------------------------


class MakeDirArgs(ToolArgs):
    path: FsPath.write_new
    parents: bool = False


def _make_dir(args: MakeDirArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path")
    if os.path.lexists(path):
        raise ToolError(f"already exists: {path}")
    if not args.parents and not path.parent.is_dir():
        raise ToolError(f"parent directory does not exist: {path.parent}")
    try:
        if args.parents:
            os.makedirs(path)
        else:
            os.mkdir(path)
    except OSError as e:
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
    src_raw: str, dst_raw: str, ctx: ToolContext, src_loc: str, dst_loc: str
) -> dict[str, Any]:
    """Move one item: same volume, never overwrites (decision D13)."""
    src = ctx.resolve(src_raw, loc=src_loc, must_exist=True, move_source=True)
    dst = ctx.resolve(dst_raw, loc=dst_loc)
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
        try:
            # Windows: rename fails if dst exists (atomic no-overwrite). Linux: the lexists check
            # above leaves a small race, recorded as a known limitation.
            os.rename(src, dst)
        except OSError as e:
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
    return _do_move(args.src, args.dst, ctx, "src", "dst")


def _verify_move(args: MoveArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    problem = _verify_item(result)
    return Verification(ok=problem is None, detail=problem or "source gone, destination intact")


def _describe_move(args: MoveArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"move {paths['src']} -> {paths['dst']}"]


class MoveItem(ToolArgs):
    src: FsPath.move_src
    dst: FsPath.write_new


class MoveBatchArgs(ToolArgs):
    moves: list[MoveItem] = Field(min_length=1, max_length=100)


def _move_batch(args: MoveBatchArgs, ctx: ToolContext) -> dict[str, Any]:
    done: list[dict[str, Any]] = []

    def report(failed: list[dict[str, Any]], next_index: int) -> dict[str, Any]:
        skipped = [{"src": m.src, "dst": m.dst} for m in args.moves[next_index:]]
        return {"done": done, "failed": failed, "skipped": skipped}

    for i, item in enumerate(args.moves):
        try:
            ctx.check()
            done.append(_do_move(item.src, item.dst, ctx, f"moves[{i}].src", f"moves[{i}].dst"))
        except Interrupted as e:
            raise Interrupted(e.reason, report([], i)) from None
        except (ToolError, PathDenied) as e:
            reason = e.reason if isinstance(e, PathDenied) else str(e)
            # A scope denial found while running (e.g. a path changed since approval) is a
            # security event, not an ordinary failure; keep the partial report either way.
            denied = (isinstance(e, PathDenied) and not isinstance(e, PathNotFound)) or (
                isinstance(e, ToolError) and e.denied
            )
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
            "List the entries of a directory (name, type, size, modified time).",
            ListDirArgs,
            RiskTier.R0,
            _list_dir,
        )
    )
    registry.register(
        Tool(
            "fs.find_files",
            "Find files and folders by name pattern (fnmatch, e.g. '*.pdf') under a directory.",
            FindFilesArgs,
            RiskTier.R0,
            _find_files,
        )
    )
    registry.register(
        Tool(
            "fs.file_info",
            "Size, type and timestamps of one file or directory.",
            FileInfoArgs,
            RiskTier.R0,
            _file_info,
        )
    )
    registry.register(
        Tool(
            "fs.read_text",
            "Read a text file (size-capped, refuses binary files).",
            ReadTextArgs,
            RiskTier.R1,
            _read_text,
            describe=_describe_read_text,
        )
    )
    registry.register(
        Tool(
            "fs.make_dir",
            "Create a new directory. Fails if it already exists.",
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
            "Move or rename up to 100 items with a single approval. Stops at the first "
            "failure; no rollback.",
            MoveBatchArgs,
            RiskTier.R2,
            _move_batch,
            _verify_batch,
            _describe_batch,
        )
    )
