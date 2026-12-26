"""`undo.apply`: take back what one task changed (9e, D82). **The owner's only**: it is not one of
the families the agent is offered (`agent/messages.py`), and the policy refuses it for the agent.

It works like the tools for many files (9d): `expand` reads the task's journals and what is on the
disk now, and works out the steps, newest change first. Every path of every step is checked by the
policy like any other argument; the question lists every step, and every item that is left alone
and why. After the yes the same is worked out again, and only the listed steps are done. The
first step that fails ends it (A302): going on could remove a folder or fill a place that the
failed item still has to pass through. It and everything older stay recorded for the next undo.

A change goes back only if the item is still as Ghost left it: a written file by its SHA-256; a
moved or deleted file by device, file number, size and modification time; a moved folder by device
and file number (its content may have changed); a new folder only if it is empty.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import Field

from ghost import platform as ghost_platform
from ghost import undo
from ghost.security.paths import PathDenied, is_link_like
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
from ghost.tools.filesystem import _do_move, _expect, _move_failure, replace_file
from ghost.tools.trash import move_to_bin


class UndoArgs(ToolArgs):
    task: str = Field(pattern=r"^(cli|[0-9a-f]{8,32})$")


class _Step(ToolArgs):
    """The paths of one step, for the policy. Which field is set says what the step is."""

    move_from: FsPath.move_src | None = None
    move_to: FsPath.write_new | None = None
    replace: FsPath.overwrite | None = None
    delete: FsPath.move_src | None = None  # a file Ghost made: to the bin
    remove_folder: FsPath.move_src | None = None  # an empty folder Ghost made
    restore: FsPath.write_new | None = None  # out of the bin


class _Plan(ToolArgs):
    steps: list[_Step]


# --- what will be there: the disk, seen through the steps planned so far --------------------------


@dataclass(frozen=True)
class _Item:
    folder: bool
    identity: undo.Identity
    real: str | None  # where its bytes are now
    sha256: str | None = None  # set when a planned step gives it other bytes


class _View:
    """The files as they will be after the planned steps: a later entry may need an earlier
    step to have happened (a file moved twice, a folder renamed after a file was put in it)."""

    def __init__(self) -> None:
        self._set: dict[str, _Item | None] = {}

    def real(self, path: str) -> str | None:
        """Where the bytes of `path` are now; None: it will not be there. The nearest planned
        item at or above `path` decides."""
        key = at = os.path.normcase(path)
        while at not in self._set:
            if (up := os.path.dirname(at)) == at:
                return key
            at = up
        item = self._set[at]
        return None if item is None or item.real is None else item.real + key[len(at) :]

    def get(self, path: str) -> _Item | None:
        if (key := os.path.normcase(path)) in self._set:
            return self._set[key]
        if (real := self.real(path)) is None:
            return None
        try:
            st = os.lstat(real)
        except OSError:
            return None
        if is_link_like(st):
            return _Item(False, (0, 0, 0, 0), None)  # never what Ghost left
        return _Item(stat.S_ISDIR(st.st_mode), undo.identity_of(st), real)

    def set(self, path: str, item: _Item | None) -> None:
        self._set[os.path.normcase(path)] = item

    def move(self, now: str, will_be: str) -> None:
        item = self.get(now)
        assert item is not None
        old, new = os.path.normcase(now), os.path.normcase(will_be)
        # what was planned away below the new place must not hide what arrives there (A304)
        for key in [k for k in self._set if k.startswith(new + os.sep)]:
            del self._set[key]
        for key in [k for k in self._set if k.startswith(old + os.sep)]:
            self._set[new + key[len(old) :]] = self._set.pop(key)  # what was planned inside
        self.set(now, None)
        self.set(will_be, item)

    def empty(self, folder: str) -> bool:
        try:
            names = {os.path.normcase(n) for n in os.listdir(self.real(folder) or "")}
        except OSError:
            return False
        key = os.path.normcase(folder)
        for path, item in self._set.items():
            if os.path.dirname(path) == key:
                name = os.path.basename(path)
                if item is None:
                    names.discard(name)
                else:
                    names.add(name)
        return not names


def _holds(item: _Item, digest: str, size: int) -> bool:
    """Is this a file with exactly these bytes?"""
    if item.folder:
        return False
    if item.sha256 is not None:
        return item.sha256 == digest
    if item.real is None or item.identity[2] != size:
        return False
    try:
        with open(item.real, "rb") as f:
            return undo.sha256(f.read(size + 1)) == digest
    except OSError:
        return False


def _same(item: _Item, folder: bool, identity: undo.Identity) -> bool:
    return item.folder == folder and undo.same_item(item.identity, folder, identity)


# --- the plan -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Planned:
    step: _Step
    line: str
    journal: Path
    index: int  # of its entry in the journal
    entry: undo.Entry
    item: _Item  # what the plan expects to act on


@dataclass
class _Planning:
    steps: list[_Planned]
    left: list[str]
    # entries whose change is not there (never made, or undone): (journal, index, how many
    # steps are planned before it)
    nothing: list[tuple[Path, int, int]]
    unreadable: int
    # (identity the older entries know, identity of the file now): old versions already back
    back: list[tuple[undo.Identity, undo.Identity]] = field(default_factory=list)


def _allowed(ctx: ToolContext, step: _Step) -> str | None:
    """Why the policy would refuse this step, or None: such an item is left alone and named,
    and the others still go back. The policy checks every path again."""
    for name, move_source, write in (
        ("move_from", True, True),
        ("move_to", False, True),
        ("replace", False, True),
        ("delete", True, True),
        ("remove_folder", True, True),
        ("restore", False, True),
    ):
        if raw := getattr(step, name):
            try:
                resolved = ctx.resolve(raw, move_source=move_source, write=write)
            except PathDenied as e:
                return e.reason
            if os.path.normcase(str(resolved)) != os.path.normcase(raw):
                return "the path now leads somewhere else"
    return None


def _one(entry: undo.Entry, journal: Path, view: _View) -> tuple[_Step, str, _Item] | str | None:
    """What undoes `entry`: (step, line, the item it acts on), a reason to leave it alone, or None
    (nothing to do). Changes `view` only when it returns a step, or an old version is back."""
    if isinstance(entry, undo.Created):
        item = view.get(entry.path)
        if item is None:
            return None
        if not _holds(item, entry.sha256, entry.size):
            return "it was changed since Ghost wrote it"
        # the bin is asked where the bytes are now, not where the file will be (A290)
        if why := ghost_platform.recycle_refusal(item.real or entry.path, entry.size):
            return f"it cannot go to the Recycle Bin ({why}), so it stays"
        view.set(entry.path, None)
        line = f"move to the Recycle Bin: {entry.path} (a file Ghost made)"
        return _Step(delete=entry.path), line, item
    if isinstance(entry, undo.Replaced):
        item = view.get(entry.path)
        if item is None:
            return "the file is no longer there"
        # the file the older entries knew (A282); `item` keeps what is there now
        before = _Item(False, entry.old_identity or item.identity, item.real, entry.old_sha256)
        if _holds(item, entry.old_sha256, entry.old_size):
            view.set(entry.path, before)
            return None
        if not _holds(item, entry.new_sha256, entry.new_size):
            return "it was changed since Ghost wrote it"
        if undo.old_bytes(journal, entry) is None:
            return "the old version is not there any more"
        view.set(entry.path, before)
        line = (
            f"put the old version back: {entry.path} ({entry.old_size} bytes, "
            f"SHA-256 {entry.old_sha256})"
        )
        return _Step(replace=entry.path), line, item
    if isinstance(entry, undo.MadeDir):
        item = view.get(entry.path)
        if item is None:
            return None
        if not item.folder:
            return "it is not a folder"
        if not view.empty(entry.path):
            return "the folder is not empty"
        view.set(entry.path, None)
        line = f"remove the empty folder {entry.path}"
        return _Step(remove_folder=entry.path), line, item
    if isinstance(entry, undo.Moved):
        there, back = view.get(entry.dst), view.get(entry.src)
        if there is not None and _same(there, entry.folder, entry.identity):
            if back is not None:
                return f"something is in the way at {entry.src}"
            parent = view.get(os.path.dirname(entry.src))
            if parent is None or not parent.folder:
                return f"the folder it was in is gone: {os.path.dirname(entry.src)}"
            view.move(entry.dst, entry.src)
            line = f"move {entry.dst} -> {entry.src}"
            return _Step(move_from=entry.dst, move_to=entry.src), line, there
        if back is not None and _same(back, entry.folder, entry.identity):
            return None
        return "it was changed, moved or removed since"
    item = view.get(entry.path)
    if item is not None:
        return None if _same(item, False, entry.identity) else "something is in the way"
    if entry.item is None:
        return "Ghost does not know where it is: look in the Recycle Bin"
    original = ghost_platform.bin_record(entry.item)
    try:
        in_bin = undo.identity_of(os.lstat(entry.item))
    except OSError:
        in_bin = None
    if original is None or original.lower() != entry.path.lower() or in_bin != entry.identity:
        return "it is no longer in the Recycle Bin"
    parent = view.get(os.path.dirname(entry.path))
    if parent is None or not parent.folder:
        return f"the folder it was in is gone: {os.path.dirname(entry.path)}"
    item = _Item(False, in_bin, entry.item)
    view.set(entry.path, item)
    return _Step(restore=entry.path), f"take out of the Recycle Bin: {entry.path}", item


def _planning(ctx: ToolContext, task: str) -> _Planning:
    assert ctx.data_dir is not None
    journals, bad = undo.load(ctx.data_dir, task)
    view, plan = _View(), _Planning([], [], [], bad)
    for journal, entries in journals:  # newest first
        for index in range(len(entries) - 1, -1, -1):
            ctx.check()
            entry = entries[index]
            where = entry.dst if isinstance(entry, undo.Moved) else entry.path
            snapshot = dict(view._set)
            prior = view.get(entry.path) if isinstance(entry, undo.Replaced) else None
            try:
                made = _one(entry, journal, view)
            except (OSError, ValueError) as e:
                made = f"it cannot be looked at ({type(e).__name__})"
            if made is None:
                plan.nothing.append((journal, index, len(plan.steps)))
                old = entry.old_identity if isinstance(entry, undo.Replaced) else None
                if old and prior and prior.identity != old:
                    plan.back.append((old, prior.identity))
            elif isinstance(made, str):
                plan.left.append(f"left alone: {where}: {made}")
            else:
                step, line, item = made
                if why := _allowed(ctx, step):
                    view._set = snapshot
                    plan.left.append(f"left alone: {where}: {why}")
                else:
                    plan.steps.append(_Planned(step, line, journal, index, entry, item))
    return plan


def _running(ctx: ToolContext, task: str) -> BinaryIO | None:
    """The task's lock, held: a task that runs cannot be undone under its own feet."""
    assert ctx.data_dir is not None
    if task == undo.CLI:
        return None
    handle = ghost_platform.try_lock_file(ctx.data_dir / "locks" / f"{task}.lock")
    if handle is None:
        raise ToolError("this task is still running: stop it first")
    return handle


def _expand_undo(
    args: UndoArgs, ctx: ToolContext, paths: Mapping[str, str]
) -> tuple[_Plan, dict[str, str]]:
    if lock := _running(ctx, args.task):
        lock.close()
    plan = _planning(ctx, args.task)
    if not plan.steps:
        why = "; ".join(plan.left) or "no change of this task is left to take back"
        raise ToolError(f"nothing to undo: {why}")
    # the question's lines travel as facts: `describe` sees only the resolved arguments
    facts = {f"plan.line[{i}]": line for i, line in enumerate(_lines(ctx, args.task, plan))}
    return _Plan(steps=[p.step for p in plan.steps]), facts


def _lines(ctx: ToolContext, task: str, plan: _Planning) -> list[str]:
    what = "your own tool calls" if task == undo.CLI else f"task {task}"
    lines = [f"undo {what}: {len(plan.steps)} change(s) go back, the newest first"]
    if task != undo.CLI and ctx.data_dir and (ctx.data_dir / "tasks" / task).is_dir():
        lines.append("this task can still be resumed: a resumed task does not know of this undo")
    lines += [p.line for p in plan.steps]
    lines += plan.left
    if any(p.step.restore for p in plan.steps):
        lines.append("a deleted file comes back only while it is still in the Recycle Bin")
    if plan.unreadable:
        lines.append(f"{plan.unreadable} damaged undo record(s) are not used")
    lines.append("what was done in web pages, programs or services is not undone")
    return lines


def _describe_undo(args: UndoArgs, paths: Mapping[str, str]) -> list[str]:
    lines: list[str] = []
    while (line := paths.get(f"plan.line[{len(lines)}]")) is not None:
        lines.append(line)
    return lines


class _Became:
    """Putting an old version back makes a new file: what the older entries and steps call by one
    identity is now another (A282)."""

    def __init__(self, data_dir: Path, task: str) -> None:
        self.data_dir, self.task = data_dir, task
        self.known: dict[undo.Identity, undo.Identity] = {}

    def now(self, identity: undo.Identity) -> undo.Identity:
        for _ in self.known:
            identity = self.known.get(identity, identity)
        return identity

    def add(self, old: undo.Identity, new: undo.Identity) -> None:
        """For the steps of this run, and written into the journals for a later one."""
        if old != new:
            self.known[old] = new
            undo.rebase(self.data_dir, self.task, old, new)


def _do_step(planned: _Planned, i: int, ctx: ToolContext, became: _Became) -> tuple[str, bool]:
    """Do one step on the approved paths, and only on the item the plan saw: somebody may have
    saved another file meanwhile (A289). Returns (path, whether
    something must be there now)."""
    loc = f"plan.steps[{i}]."
    step, entry = planned.step, planned.entry
    want = became.now(planned.item.identity)
    if step.move_from:
        _do_move(
            step.move_from,
            step.move_to or "",
            ctx,
            loc + "move_from",
            loc + "move_to",
            expect=want,
        )
        return step.move_to or "", True
    if step.replace:
        assert isinstance(entry, undo.Replaced)
        path = ctx.resolve(step.replace, loc=loc + "replace", must_exist=True, write=True)
        _expect(path, False, want)
        old = undo.old_bytes(planned.journal, entry)
        now = path.read_bytes()
        if old is None or undo.sha256(now) != entry.new_sha256:
            raise ToolError("it changed while the question was open", denied=True)
        replace_file(path, now, old)
        # saved before this entry leaves its journal: a later undo still finds the file
        after = entry.old_identity or planned.item.identity
        became.add(after, undo.identity_of(os.stat(path)))
        return str(path), True
    if step.delete:
        path = ctx.resolve(step.delete, loc=loc + "delete", must_exist=True, move_source=True)
        assert isinstance(entry, undo.Created)
        if undo.sha256(path.read_bytes()) != entry.sha256:
            raise ToolError("it changed while the question was open", denied=True)
        move_to_bin(path, want)
        return str(path), False
    if step.remove_folder:
        path = ctx.resolve(step.remove_folder, loc=loc + "remove_folder", move_source=True)
        _expect(path, True, want)
        os.rmdir(path)  # an empty folder only; it fails otherwise
        return str(path), False
    assert step.restore and isinstance(entry, undo.Trashed) and entry.item
    path = ctx.resolve(step.restore, loc=loc + "restore", write=True)
    _expect(Path(entry.item), False, want)
    ghost_platform.restore_from_bin(entry.item, str(path))
    return str(path), True


def _drop(finished: list[tuple[Path, int]]) -> None:
    """Take the entries that are dealt with out of their journals."""
    gone: dict[Path, set[int]] = {}
    for journal, index in finished:
        gone.setdefault(journal, set()).add(index)
    for journal, indexes in gone.items():
        with suppress(OSError, ValueError):  # an entry too many does no harm
            entries = undo.Record.model_validate_json(journal.read_bytes()).entries
            undo.save(journal, [e for i, e in enumerate(entries) if i not in indexes])


def _undo(args: UndoArgs, ctx: ToolContext) -> dict[str, Any]:
    lock = _running(ctx, args.task)
    try:
        plan = _planning(ctx, args.task)
        if tuple(_lines(ctx, args.task, plan)) != ctx.approved:
            raise ToolError("this is not the list you approved: nothing was changed", denied=True)
        assert ctx.data_dir is not None
        became = _Became(ctx.data_dir, args.task)
        try:
            for old, new in plan.back:
                became.add(old, new)
        except OSError as e:
            raise ToolError(f"the undo records cannot be saved: nothing was changed: {e}") from e
        finished: list[tuple[Path, int]] = []
        did: list[str] = []
        advice = ""
        there: dict[str, bool] = {}  # path -> must something be there at the end
        failed: list[str] = []

        def went_back() -> str:
            note = f"{len(did)} change(s) had already been taken back"
            return note + (": " + "; ".join(did[:10]) + ("; ..." if len(did) > 10 else "")) * bool(
                did
            )

        def report() -> dict[str, Any]:
            return {
                "undone": len(did),
                "failed": failed,
                "advice": advice,
                "left_alone": plan.left,
                "checks": sorted(there.items()),
            }

        try:
            for i, planned in enumerate(plan.steps):
                ctx.check()
                try:
                    path, exists = _do_step(planned, i, ctx, became)
                except Interrupted:
                    raise
                except (ToolError, PathDenied, OSError) as e:
                    reason, _ = _move_failure(e)
                    failed.append(f"{planned.line}: {reason}")
                    advice = (
                        f"undo stopped there; {len(plan.steps) - i - 1} step(s) not tried. "
                        "Close the program that uses it and undo again. "
                    ) + went_back()
                    break
                finished.append((planned.journal, planned.index))
                did.append(planned.line)
                if moved := planned.step.move_from:  # what was checked inside a folder moves too
                    for old_path in [p for p in there if p.startswith(moved + os.sep)]:
                        there[path + old_path[len(moved) :]] = there.pop(old_path)
                    there[moved] = False
                there[path] = exists
        except Interrupted as e:
            raise Interrupted(e.reason, report(), note=went_back()) from None
        finally:
            # whatever was done leaves the journals, also after Stop or a failed step; what is
            # older than the step it ended at stays, the empty-handed entries too
            done = len(finished)
            _drop(finished + [(j, n) for j, n, before in plan.nothing if before <= done])
    finally:
        if lock is not None:
            lock.close()
    return report()


def _verify_undo(args: UndoArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    wrong = [p for p, there in result.get("checks", []) if os.path.lexists(p) != there]
    detail = "; ".join(wrong[:3]) or f"{result.get('undone', 0)} change(s) taken back"
    if result.get("failed"):
        detail += f"; failed: {result['failed'][0]}; {result['advice']}"
    return Verification(ok=not wrong and not result.get("failed"), detail=detail)


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            "undo.apply",
            "Take back what a task changed (for the owner only).",
            UndoArgs,
            RiskTier.R3,
            _undo,
            _verify_undo,
            _describe_undo,
            single_operation=True,
            expand=_expand_undo,
        )
    )
