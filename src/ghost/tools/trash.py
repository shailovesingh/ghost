"""`fs.trash`: one file to the Recycle Bin (9e, D81). R3, asked alone, never deleted for good.

The walls are in `platform.py` (what Ghost reads beforehand, and the helper in which Windows asks
rather than delete for good). Here: the path rules of moving a file away, no folders and no links,
the question names the very file (size, date and file number), and that file is checked again,
with a handle held on it, right before it goes."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from ghost import platform as ghost_platform
from ghost import undo
from ghost.security.paths import PathNotFound, confirm_final, is_link_like
from ghost.tools.base import (
    FsPath,
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
    Verification,
)
from ghost.tools.filesystem import _expect, _pinned, journal, keep


class TrashArgs(ToolArgs):
    path: FsPath.move_src


def _checked(raw: str, path: Path) -> os.stat_result:
    """An ordinary file, reached without a link, that the bin can take. `ToolError` if not."""
    try:
        if is_link_like(os.lstat(os.path.expanduser(raw))):
            raise ToolError(f"links are not deleted: {path}")
        st = os.lstat(path)
    except FileNotFoundError:
        raise PathNotFound("path does not exist") from None
    except OSError as e:
        raise ToolError(f"the file cannot be looked at: {e}") from e
    if not stat.S_ISREG(st.st_mode) or is_link_like(st):
        raise ToolError(f"only one ordinary file can be deleted, not a folder or a link: {path}")
    if why := ghost_platform.recycle_refusal(str(path), st.st_size):
        raise ToolError(f"not deleted: {why}")
    return st


def _file_line(st: os.stat_result) -> str:
    """Names the very file: the tool looks for this line in what the owner approved."""
    try:
        changed = f"{datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M:%S}"
    except (OSError, OverflowError, ValueError):
        changed = "at an unknown date"
    return f"{st.st_size} bytes, last changed {changed}, file number {st.st_ino}"


def _describe_trash(args: TrashArgs, paths: Mapping[str, str]) -> list[str]:
    path = Path(paths["path"])
    st = _checked(args.path, path)
    return [f"move to the Recycle Bin: {path}", _file_line(st)]


def move_to_bin(path: Path, expect: undo.Identity | None = None) -> str:
    """Move the file to the bin and return where it is there. A handle is held across: it must
    name `path` before, and the bin's item after (R5). The bin is checked again here, so that
    every caller has the check of the moment: each delete fills it (A295)."""
    with _pinned(path, "not deleted") as pin:
        if pin is not None:
            confirm_final(pin.where(), path)
        if expect is not None:
            _expect(path, False, expect)
        if why := ghost_platform.recycle_refusal(str(path), os.lstat(path).st_size):
            raise ToolError(f"not deleted: {why}")
        try:
            item = ghost_platform.recycle(str(path))
        except ghost_platform.RecycleRefused as e:
            raise ToolError(f"not deleted: {e}") from e
        except ghost_platform.DeletedForGood as e:
            raise ToolError(f"{path}: {e}", {"path": str(path)}) from e
        if pin is not None and pin.where().lower() != item.lower():
            raise ToolError(
                f"the item that moved is not the one that was approved ({path} -> {item})",
                {"path": str(path)},
                denied=True,
            )
    return item


def _trash(args: TrashArgs, ctx: ToolContext) -> dict[str, Any]:
    path = ctx.resolve(args.path, loc="path", move_source=True)
    st = _checked(args.path, path)
    if _file_line(st) not in ctx.approved:
        raise ToolError("this is not the file you approved: nothing was deleted", denied=True)
    ctx.check()
    kept = journal(ctx)
    entry = undo.Trashed(path=str(path), identity=undo.identity_of(st))
    keep(kept, entry)
    try:
        item = move_to_bin(path)
    except BaseException:
        if os.path.lexists(path):  # nothing was deleted
            kept.take_back()
        raise
    # the model is told the path only: the bin's own holds the account's number (A300)
    result = {"path": str(path), "bin_item": item}
    try:
        kept.replace_last(entry.model_copy(update={"item": item}))
    except OSError:  # it is in the bin; only Undo will not know where
        return result | {"notice": "undo cannot bring this back"}
    return result


def _verify_trash(args: TrashArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    path, item = result["path"], result.pop("bin_item")  # for this check only
    original = ghost_platform.bin_record(item)
    ok = (
        not os.path.lexists(path)
        and os.path.lexists(item)
        and original is not None
        and original.lower() == path.lower()
    )
    return Verification(
        ok=ok,
        detail="gone, and in the Recycle Bin" if ok else "it is not in the Recycle Bin",
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            "fs.trash",
            "Move a file to the Recycle Bin.",
            TrashArgs,
            RiskTier.R3,
            _trash,
            _verify_trash,
            _describe_trash,
            single_operation=True,
        )
    )
