"""Core types shared by every tool and by the executor.

A *tool* is a named, typed, risk-tiered function. The registry is the menu the executor
(and later the LLM) can pick from; nothing outside the registry can be executed.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict

from ghost.security.paths import PathDenied, resolve_in_roots

# --- risk tiers (see the table in CLAUDE.md) ---------------------------------------------


class RiskTier(IntEnum):
    R0 = 0  # observe metadata
    R1 = 1  # observe content
    R2 = 2  # reversible change
    R3 = 3  # consequential
    R4 = 4  # forbidden


# --- path-typed arguments -----------------------------------------------------------------


@dataclass(frozen=True)
class PathArg:
    """Marker stored in a field's metadata. The policy finds paths only through this."""

    mode: Literal["read", "write_new", "move_src"]


class FsPath:
    """`FsPath.read`, `FsPath.write_new`, `FsPath.move_src`: `str` plus a `PathArg` marker."""

    read = Annotated[str, PathArg("read")]
    write_new = Annotated[str, PathArg("write_new")]
    move_src = Annotated[str, PathArg("move_src")]


class ToolArgs(BaseModel):
    """Base for every tool's arguments: unknown fields and wrong types are errors."""

    model_config = ConfigDict(extra="forbid", strict=True)


def iter_path_args(model: BaseModel, prefix: str = "") -> Iterator[tuple[str, str, str]]:
    """Yield `(location, mode, raw_value)` for every FsPath in `model`, nested ones included."""
    for name, info in type(model).model_fields.items():
        value = getattr(model, name)
        marker = next((m for m in info.metadata if isinstance(m, PathArg)), None)
        if marker is not None:
            yield f"{prefix}{name}", marker.mode, value
        elif isinstance(value, BaseModel):
            yield from iter_path_args(value, f"{prefix}{name}.")
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, BaseModel):
                    yield from iter_path_args(item, f"{prefix}{name}[{i}].")


_PATHISH_NAME = re.compile(r"path|dir|root|src|dst|file|folder|target|dest")


def _is_args_model(ann: Any) -> bool:
    return isinstance(ann, type) and issubclass(ann, ToolArgs)


def _plain_ok(ann: Any) -> bool:
    """Scalars, Literal, Enum, and list/Optional of those: shapes that can't hold a path."""
    if ann is type(None) or ann in (str, int, float, bool):
        return True
    if isinstance(ann, type) and issubclass(ann, Enum):
        return True
    origin, args = get_origin(ann), get_args(ann)
    if origin is Literal:
        return True
    if origin is list:
        return len(args) == 1 and _plain_ok(args[0])
    if origin is Union or origin is UnionType:
        return all(_plain_ok(a) for a in args)
    return False


def unmarked_path_fields(model: type[BaseModel]) -> list[str]:
    """Registration guard, an allow-list: it returns a problem for every field that is not
    one of the shapes the policy can inspect, so unknown shapes fail closed.

    Allowed: a field-level `FsPath` (on a `str`); plain scalars, `Literal`, `Enum` and
    list/Optional of those; a `ToolArgs` subclass or `list[ToolArgs subclass]`, checked
    recursively. Everything else (tuple, dict, TypedDict, dataclass, NamedTuple, type aliases,
    `list[FsPath]`, ...) could hide a path from `iter_path_args`. Names that look like paths
    must also be `FsPath`.
    """
    problems = []
    for name, info in model.model_fields.items():
        where = f"{model.__name__}.{name}"
        ann = info.annotation
        if any(isinstance(m, PathArg) for m in info.metadata):
            if ann is not str:
                problems.append(f"{where} (FsPath must be a plain str)")
        elif _PATHISH_NAME.search(name):
            problems.append(where)
        elif _plain_ok(ann):
            pass
        elif _is_args_model(ann):
            problems.extend(unmarked_path_fields(ann))
        elif get_origin(ann) is list and _is_args_model(get_args(ann)[0]):
            problems.extend(unmarked_path_fields(get_args(ann)[0]))
        else:
            problems.append(f"{where} (unsupported shape: {ann!r})")
    return problems


# --- cancellation, errors, context --------------------------------------------------------


class CancelToken:
    """Cooperative cancellation flag; tools check it between units of work."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


class ToolError(Exception):
    """A tool failed in an expected way. `data` carries any partial result. `denied=True`
    marks a security refusal found while running (e.g. a path changed after approval)."""

    def __init__(
        self, message: str, data: dict[str, Any] | None = None, *, denied: bool = False
    ) -> None:
        super().__init__(message)
        self.data = data or {}
        self.denied = denied


class Interrupted(ToolError):
    """The tool stopped because of cancellation or the deadline. `reason` is the cause."""

    def __init__(self, reason: Literal["cancelled", "timeout"], data: dict[str, Any] | None = None):
        super().__init__(reason, data)
        self.reason = reason


@dataclass(frozen=True)
class ToolContext:
    """Everything a tool (or the policy) may use. Tools never read settings themselves."""

    roots: tuple[Path, ...]
    cancel: CancelToken
    deadline: float  # time.monotonic() value
    denied: tuple[Path, ...] = ()  # always off limits (e.g. the data dir)
    decided: Mapping[str, str] = field(default_factory=dict)  # arg location -> approved path

    def check(self) -> None:
        """Call between units of work. Timeouts are cooperative (decision D11)."""
        if self.cancel.cancelled:
            raise Interrupted("cancelled")
        if time.monotonic() > self.deadline:
            raise Interrupted("timeout")

    def resolve(
        self,
        raw: str,
        *,
        loc: str | None = None,
        must_exist: bool = False,
        move_source: bool = False,
    ) -> Path:
        """Scope-check and resolve `raw`. With `loc`, also require that the result is the same
        path the policy approved (closes the check/use gap, risk R5)."""
        path = resolve_in_roots(
            raw, self.roots, must_exist=must_exist, denied=self.denied, move_source=move_source
        )
        approved = self.decided.get(loc) if loc is not None else None
        if approved is not None and approved != str(path):
            raise PathDenied("path changed since it was approved")
        return path


# --- results ------------------------------------------------------------------------------


class Verification(BaseModel):
    ok: bool
    detail: str


Status = Literal["ok", "error", "denied", "invalid", "cancelled"]


class Observation(BaseModel):
    """The only thing the executor returns. Exceptions never escape `execute()`."""

    ok: bool
    tool: str
    status: Status
    data: dict[str, Any] = {}
    error: str | None = None
    verified: bool | None = None  # None: nothing to verify
    audit_id: int | None = None


# --- tools and registry -------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[ToolArgs]
    risk: RiskTier
    run: Callable[[Any, ToolContext], dict[str, Any]]
    # Post-condition check. Required for R2+.
    verify: Callable[[Any, dict[str, Any], ToolContext], Verification | None] | None = None
    # Human-readable operation lines for the approval prompt, built from the resolved paths
    # (`location -> path`). Required for R2+; the approval hash covers exactly these lines.
    describe: Callable[[Any, Mapping[str, str]], list[str]] | None = None

    def __post_init__(self) -> None:
        if self.risk >= RiskTier.R2 and (self.verify is None or self.describe is None):
            raise ValueError(f"{self.name}: R2+ tools must define verify and describe")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.name}")
        if bad := unmarked_path_fields(tool.args_model):
            raise ValueError(f"{tool.name}: path-like fields must be FsPath: {bad}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return sorted(self._tools.values(), key=lambda t: t.name)

    def schemas(self) -> list[dict[str, Any]]:
        """JSON Schema per tool, for LLM tool calling (Phase 3)."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "parameters": t.args_model.model_json_schema(),
            }
            for t in self.all()
        ]
