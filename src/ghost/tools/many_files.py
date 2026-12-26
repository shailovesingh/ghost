"""Tools for many files (9d, D78/D79): the model gives a rule, Ghost works out the list.

Each tool has an `expand` function that lists the folder and returns every path the call would
touch, as `FsPath` fields. The policy checks each of them like any other path argument, before the
question and again after the yes, and the question (`describe`) is built from those resolved paths.
The tool then acts only on those paths (`ctx.decided`): it never works the list out again. A folder
that changed during the question gives other lines, so another hash, and the call is refused.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import os
import re
import stat
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ghost import undo
from ghost.security.paths import MAX_NAME, PathDenied, is_link_like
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
from ghost.tools.filesystem import (
    _RUNS_CODE,
    _confirm_opened,
    _do_move,
    _move_failure,
    _warning,
    _write_new_file,
    journal,
    keep,
)

MAX_FILES = 200
MAX_JOIN_BYTES = 20 * 1024 * 1024
_FIELDS = ("name", "ext", "date", "year", "month", "n")
_FIELD = re.compile(r"\{([^{}]*)\}")
_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0) | getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0)


class _Source(ToolArgs):
    path: FsPath.read


class _NewDir(ToolArgs):
    path: FsPath.write_new


class _Move(ToolArgs):
    src: FsPath.move_src
    dst: FsPath.write_new


class _MovePlan(ToolArgs):
    new_dirs: list[_NewDir]
    moves: list[_Move]


class _JoinPlan(ToolArgs):
    sources: list[_Source]


def _match(folder: Path, pattern: str, ctx: ToolContext) -> tuple[list[tuple[str, Any]], dict]:
    """The files directly in `folder` that match, in order of name, and what was left out: links,
    and hidden or system files (every Windows user folder holds a `desktop.ini`)."""
    if "/" in pattern or "\\" in pattern:
        raise ToolError("pattern matches names only; it must not contain path separators")
    files: list[tuple[str, os.stat_result]] = []
    left = {"links": 0, "hidden": 0}
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                ctx.check()
                if not fnmatch.fnmatch(entry.name, pattern):
                    continue
                st = entry.stat(follow_symlinks=False)
                if is_link_like(st):
                    left["links"] += 1
                elif not stat.S_ISREG(st.st_mode):
                    continue
                elif getattr(st, "st_file_attributes", 0) & _HIDDEN:
                    left["hidden"] += 1
                else:
                    files.append((entry.name, st))
    except OSError as e:
        raise ToolError(f"the folder cannot be listed: {type(e).__name__}: {folder}") from None
    if len(files) > MAX_FILES:
        raise ToolError(f"{len(files)} files match; at most {MAX_FILES} at once. Nothing was done")
    if not files:
        raise ToolError(f"no file directly in {folder} matches {pattern!r}")
    files.sort(key=lambda f: (f[0].lower(), f[0]))
    return files, {f"plan.{k}": str(v) for k, v in left.items() if v}


def _left_out(paths: Mapping[str, str]) -> list[str]:
    words = {"links": "link(s)", "hidden": "hidden or system file(s)"}
    return [f"left out: {paths[f'plan.{k}']} {w}" for k, w in words.items() if f"plan.{k}" in paths]


def _numbered(paths: Mapping[str, str], key: str, field: str) -> list[str]:
    """`plan.<key>[0].<field>`, `[1]`, ... of the resolved paths, in order."""
    out: list[str] = []
    while (value := paths.get(f"plan.{key}[{len(out)}].{field}")) is not None:
        out.append(value)
    return out


# --- fs.move_by_rule (R2) -----------------------------------------------------------------


class MoveByRuleArgs(ToolArgs):
    folder: FsPath.read
    pattern: str = Field(min_length=1, max_length=200)
    to: str = Field(min_length=1, max_length=200)


def _check_template(to: str) -> None:
    """A template is not a program: the listed fields only, a relative path, no `.` or `..`."""
    rest = _FIELD.sub(lambda m: "" if m[1] in _FIELDS else m[0], to)
    if "{" in rest or "}" in rest:
        fields = " ".join(f"{{{f}}}" for f in _FIELDS)
        raise ToolError(f"`to` may use only these fields, with no format options: {fields}")
    if ":" in to or any(p in ("", ".", "..") for p in re.split(r"[\\/]", to)):
        raise ToolError("`to` is a path inside the folder: not absolute, no `..`, no `:`")
    if set('<>"|?*') & set(to):
        raise ToolError('`to` may not hold < > " | ? * (no file can be named so)')


def _ending(name: str) -> str:
    return name[name.rfind(".") :].lower() if "." in name else ""


def _new_name(to: str, name: str, st: os.stat_result, n: str) -> list[str]:
    """The template filled in for one file. One substitution: what a file name holds is never
    read as a field."""
    stem, ext = os.path.splitext(name)
    try:
        day = datetime.fromtimestamp(st.st_mtime)  # local time, as Explorer shows it
    except (OSError, OverflowError, ValueError):
        raise ToolError(f"the date of {name} cannot be read") from None
    values = {
        "name": stem,
        "ext": ext,
        "date": f"{day:%Y-%m-%d}",
        "year": f"{day:%Y}",
        "month": f"{day:%m}",
        "n": n,
    }
    parts = re.split(r"[\\/]", _FIELD.sub(lambda m: values[m[1]], to))
    if any(p in ("", ".", "..") for p in parts):
        raise ToolError(f"the rule gives no usable name for {name}")
    if any(len(p.encode("utf-16-le", errors="replace")) // 2 > MAX_NAME for p in parts):
        raise ToolError(f"the new name for {name} is longer than {MAX_NAME} characters")
    # Windows' idea of an ending is what follows the last dot, so `.bat` alone is one (A269)
    if _ending(parts[-1]) != _ending(name) or (
        parts[-1].lower().endswith(tuple(_RUNS_CODE))
        and not name.lower().endswith(tuple(_RUNS_CODE))
    ):
        raise ToolError(f"{name} -> {parts[-1]}: the rule would change the file's ending: refused")
    return parts


def _expand_move(
    args: MoveByRuleArgs, ctx: ToolContext, paths: Mapping[str, str]
) -> tuple[_MovePlan, dict[str, str]]:
    _check_template(args.to)
    folder = Path(paths["folder"])
    files, facts = _match(folder, args.pattern, ctx)
    width = max(2, len(str(len(files))))
    moves: list[_Move] = []
    taken: dict[str, str] = {}  # target, lower case -> the file that gets it
    new_dirs: set[Path] = set()
    spelled: dict[str, Path] = {}  # folder, lower case -> the one spelling it gets (A264)
    unchanged = 0
    for number, (name, st) in enumerate(files, 1):
        ctx.check()
        src = str(folder / name)
        *parts, last = _new_name(args.to, name, st, f"{number:0{width}d}")
        where = folder
        for part in parts:  # on Windows `JPG` and `jpg` are one folder: one spelling for both
            where = spelled.setdefault(str(where / part).lower(), where / part)
        dst = str(where / last)
        if other := taken.get(dst.lower()):
            raise ToolError(f"{other} and {name} would get the same name: {dst}")
        taken[dst.lower()] = name
        if dst == src:
            unchanged += 1
            continue
        if dst.lower() == src.lower():
            raise ToolError(f"{name}: only upper and lower case would change, which is not done")
        parent = Path(dst).parent
        if not Path(os.path.realpath(parent)).is_relative_to(folder):
            raise ToolError(f"{dst} leads out of the folder")
        if os.path.lexists(dst):
            raise ToolError(f"the target already exists: {dst}")
        while parent != folder and not parent.is_dir():
            if os.path.lexists(parent):
                raise ToolError(f"a file is where a folder is needed: {parent}")
            new_dirs.add(parent)
            parent = parent.parent
        moves.append(_Move(src=src, dst=dst))
    if clash := [d for d in new_dirs if str(d).lower() in taken]:
        raise ToolError(f"one name would be both a file and a new folder: {clash[0]}")
    if not moves:
        raise ToolError("nothing to do: every matching file already has that name")
    if unchanged:
        facts["plan.unchanged"] = str(unchanged)
    ordered = sorted(new_dirs, key=lambda d: (len(d.parts), str(d).lower()))
    return _MovePlan(new_dirs=[_NewDir(path=str(d)) for d in ordered], moves=moves), facts


def _move_line(src: str, dst: str) -> str:
    return f"move {src} -> {dst}"


def _dir_line(path: str) -> str:
    return f"create the folder {path}"


def _describe_move_by_rule(args: MoveByRuleArgs, paths: Mapping[str, str]) -> list[str]:
    sources = _numbered(paths, "moves", "src")
    targets = _numbered(paths, "moves", "dst")
    # the model's own text is quoted and comes after Ghost's words (A268)
    lines = [
        f"{len(sources)} file(s) in {paths['folder']}: rule {args.to!r}, pattern {args.pattern!r}"
    ]
    if any(f"{{{f}}}" in args.to for f in ("date", "year", "month")):
        lines.append("a date here is the day the file was last changed, not when a photo was taken")
    lines += _left_out(paths)
    if "plan.unchanged" in paths:
        lines.append(f"left as they are: {paths['plan.unchanged']} file(s) already named so")
    lines += [_dir_line(d) for d in _numbered(paths, "new_dirs", "path")]
    lines += [_move_line(s, d) for s, d in zip(sources, targets, strict=True)]
    return lines


def _move_by_rule(args: MoveByRuleArgs, ctx: ToolContext) -> dict[str, Any]:
    folders = _numbered(ctx.decided, "new_dirs", "path")
    sources = _numbered(ctx.decided, "moves", "src")
    targets = _numbered(ctx.decided, "moves", "dst")
    approved = set(ctx.approved)
    wanted = [_dir_line(d) for d in folders]
    wanted += [_move_line(s, d) for s, d in zip(sources, targets, strict=True)]
    if not sources or not approved.issuperset(wanted):
        raise ToolError("this is not the list you approved: nothing was changed", denied=True)
    made: list[str] = []
    done: list[dict[str, Any]] = []
    total = len(sources)

    def report(failed: list[dict[str, str]]) -> dict[str, Any]:
        # counts, not the list: the model gave a rule to save those tokens (A262)
        return {
            "moved": len(done),
            "not_moved": total - len(done),
            "folders_made": len(made),
            "failed": failed,
        }

    def so_far() -> str:
        return (
            f"{len(done)} of {total} files were moved, the other {total - len(done)} were not; "
            f"{len(made)} folder(s) were created"
        )

    failing = ""  # the item being worked on, for the message
    kept = journal(ctx)
    try:
        for i, folder in enumerate(folders):
            ctx.check()
            failing = folder
            path = ctx.resolve(folder, loc=f"plan.new_dirs[{i}].path", write=True)
            keep(kept, undo.MadeDir(path=str(path)))
            try:
                os.mkdir(path)
            except OSError:
                kept.take_back()
                raise
            made.append(str(path))
        for i, (src, dst) in enumerate(zip(sources, targets, strict=True)):
            ctx.check()
            failing = src
            locs = f"plan.moves[{i}].src", f"plan.moves[{i}].dst"
            done.append(_do_move(src, dst, ctx, *locs, kept))
    except Interrupted as e:
        raise Interrupted(e.reason, report([]), note=so_far()) from None
    except (ToolError, PathDenied, OSError) as e:
        reason, denied = _move_failure(e)
        raise ToolError(
            f"stopped at {failing}: {reason}. {so_far()}",
            report([{"item": failing, "error": reason}]),
            denied=denied,
        ) from None
    return report([])


def _verify_move_by_rule(
    args: MoveByRuleArgs, result: dict[str, Any], ctx: ToolContext
) -> Verification:
    moved = result.get("moved", 0)  # the moves are made in order and stop at the first failure
    pairs = zip(
        _numbered(ctx.decided, "moves", "src"),
        _numbered(ctx.decided, "moves", "dst"),
        strict=True,
    )
    problems = [
        f"not moved: {src}"
        for src, dst in list(pairs)[:moved]
        if os.path.lexists(src) or not os.path.isfile(dst)
    ]
    return Verification(ok=not problems, detail="; ".join(problems[:3]) or f"{moved} moves intact")


# --- fs.join_files (R2) -------------------------------------------------------------------


class JoinFilesArgs(ToolArgs):
    folder: FsPath.read
    pattern: str = Field(min_length=1, max_length=200)
    out: FsPath.write_new
    kind: Literal["text", "csv"]


def _expand_join(
    args: JoinFilesArgs, ctx: ToolContext, paths: Mapping[str, str]
) -> tuple[_JoinPlan, dict[str, str]]:
    folder = Path(paths["folder"])
    files, facts = _match(folder, args.pattern, ctx)
    if sum(st.st_size for _, st in files) > MAX_JOIN_BYTES:
        raise ToolError(f"the files are larger than {MAX_JOIN_BYTES} bytes together")
    return _JoinPlan(sources=[_Source(path=str(folder / name)) for name, _ in files]), facts


def _joined(sources: list[str], kind: str, ctx: ToolContext | None = None) -> tuple[bytes, int]:
    """The bytes the new file will hold, and their number of lines. No error message here ever
    holds anything from inside a file: the content is not for the model."""
    chunks: list[str] = []
    header: list[str] | None = None
    end, bom, total = "", False, 0
    for index, raw in enumerate(sources):
        if ctx is not None:
            ctx.check()
        path = Path(raw)
        try:
            with open(path, "rb") as f:
                _confirm_opened(f.fileno(), path)  # R5: before a byte is read
                data = f.read(MAX_JOIN_BYTES - total + 1)
        except OSError as e:
            raise ToolError(f"cannot be read: {type(e).__name__}: {path}") from None
        total += len(data)
        if total > MAX_JOIN_BYTES:
            raise ToolError(f"the files are larger than {MAX_JOIN_BYTES} bytes together")
        if b"\0" in data:
            raise ToolError(f"binary file (contains NUL bytes): {path}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"not UTF-8 text: {path}") from None
        if text.startswith("\ufeff"):
            bom, text = bom or index == 0, text[1:]
        if not end and text:
            end = "\r\n" if "\r\n" in text else "\n"
        if kind == "csv":
            buffer = io.StringIO(text, newline="")
            rows = csv.reader(buffer, strict=True)
            try:
                first = next(rows, None)
                body = buffer.tell()  # where the header record ends
                for _ in rows:  # a quote left open would swallow the files that follow
                    pass
            except csv.Error:
                raise ToolError(
                    f"not valid comma-separated CSV (or a field is too large): {path}"
                ) from None
            if not first:
                raise ToolError(f"no header line: {path}")
            if header is None:
                header = first
            elif first != header:
                raise ToolError(
                    f"{path.name} has a different header line than {Path(sources[0]).name}"
                )
            else:
                text = text[body:]
        if text and not text.endswith(("\n", "\r")):
            text += end
        chunks.append(text)
    joined = "".join(chunks)
    lines = len(io.StringIO(joined, newline="").readlines())
    return (("\ufeff" if bom else "") + joined).encode("utf-8"), lines


def _join_line(data: bytes, lines: int) -> str:
    """The line of the question that says what will be written: the tool looks for it in what the
    owner approved, so a source that changed meanwhile is refused."""
    digest = hashlib.sha256(data).hexdigest()
    return f"the new file: {len(data)} bytes, {lines} line(s), SHA-256 {digest}"


def _new_output(path: Path) -> None:
    if os.path.lexists(path):
        raise ToolError(f"already exists: {path}. This tool never replaces a file")
    if not path.parent.is_dir():
        raise ToolError(f"parent directory does not exist: {path.parent}")


def _describe_join(args: JoinFilesArgs, paths: Mapping[str, str]) -> list[str]:
    out = Path(paths["out"])
    _new_output(out)
    sources = _numbered(paths, "sources", "path")
    data, lines = _joined(sources, args.kind)
    return [
        *_warning(out),
        f"join {len(sources)} {args.kind} file(s) in {paths['folder']} into the new file {out} "
        f"(pattern {args.pattern!r})",
        _join_line(data, lines),
        *(["the header line is kept once"] if args.kind == "csv" else []),
        *_left_out(paths),
        "the files, in this order (they are not changed):",
        *(f"source {p}" for p in sources),
    ]


def _join_files(args: JoinFilesArgs, ctx: ToolContext) -> dict[str, Any]:
    sources = _numbered(ctx.decided, "sources", "path")
    for i, source in enumerate(sources):
        ctx.resolve(source, loc=f"plan.sources[{i}].path", must_exist=True)
    data, lines = _joined(sources, args.kind, ctx)
    approved = set(ctx.approved)
    if _join_line(data, lines) not in approved or not approved.issuperset(
        f"source {p}" for p in sources
    ):
        raise ToolError("the files are not the ones you approved: nothing was written", denied=True)
    out = ctx.resolve(args.out, loc="out", write=True)
    _new_output(out)
    ctx.check()
    kept = journal(ctx)
    keep(kept, undo.Created(path=str(out), sha256=undo.sha256(data), size=len(data)))
    try:
        _write_new_file(out, data)  # exclusive; removed again if anything fails
    except OSError as e:
        kept.take_back()
        raise ToolError(f"could not write the file: {e}") from e
    return {"path": str(out), "files": len(sources), "bytes": len(data), "lines": lines}


def _verify_join(args: JoinFilesArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    ok = _join_line(Path(result["path"]).read_bytes(), result["lines"]) in ctx.approved
    return Verification(
        ok=ok, detail="the file holds what was approved" if ok else "the file's content differs"
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            "fs.move_by_rule",
            "Rename or sort a folder's files by one rule, one approval, max 200. `to`: new path "
            "inside it from {name} {ext} {date} {year} {month} {n}.",
            MoveByRuleArgs,
            RiskTier.R2,
            _move_by_rule,
            _verify_move_by_rule,
            _describe_move_by_rule,
            single_operation=True,
            expand=_expand_move,
        )
    )
    registry.register(
        Tool(
            "fs.join_files",
            "Join a folder's text or CSV files into a new file `out`.",
            JoinFilesArgs,
            RiskTier.R2,
            _join_files,
            _verify_join,
            _describe_join,
            single_operation=True,
            expand=_expand_join,
        )
    )
