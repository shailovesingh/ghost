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
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, StringConstraints

from ghost.security.paths import PathDenied, resolve_in_roots

if TYPE_CHECKING:  # only for annotations: tools.desktop and tools.browser import this module
    from ghost.documents import Reader
    from ghost.llm import VisionReply
    from ghost.memory import MemoryStore
    from ghost.services.store import Services
    from ghost.storage import AuditLog
    from ghost.tools.browser import WebState
    from ghost.tools.desktop import DesktopAdapter

# --- risk tiers (see the table in CLAUDE.md) ---------------------------------------------


class RiskTier(IntEnum):
    R0 = 0  # observe metadata
    R1 = 1  # observe content
    R2 = 2  # reversible change
    R3 = 3  # consequential
    R4 = 4  # forbidden


WEB_SEARCH = "web.search"
MCP_TOOLS, MCP_CALL = "mcp.tools", "mcp.call"
# Connected services that need no account: what they return is public (D66).
PUBLIC_SERVICES = frozenset({"learn", "deepwiki"})


def reads_private_data(tool_name: str, risk: int | None, service: str | None = None) -> bool:
    """D29: did this call read something of the owner's (file text, window contents, memory, an
    account)? An R1 tool does, unless what it reads is public: a page of the browser, or web search
    results. A call to a connected service does unless the service is one of the public ones; a
    `service` that is not known counts as private (D66). The one rule for the executor and for the
    audit log, which rebuilds the mark on a resume."""
    if tool_name == MCP_CALL:
        return service not in PUBLIC_SERVICES
    return risk == RiskTier.R1 and not tool_name.startswith(("browser.", "web."))


# --- path-typed arguments -----------------------------------------------------------------


@dataclass(frozen=True)
class PathArg:
    """Marker stored in a field's metadata. The policy finds paths only through this."""

    mode: Literal["read", "write_new", "overwrite", "move_src"]


class FsPath:
    """`FsPath.read`, `.write_new`, `.overwrite`, `.move_src`: `str` plus a `PathArg` marker."""

    read = Annotated[str, PathArg("read")]
    write_new = Annotated[str, PathArg("write_new")]
    overwrite = Annotated[str, PathArg("overwrite")]
    move_src = Annotated[str, PathArg("move_src")]


class ToolArgs(BaseModel):
    """Base for every tool's arguments: unknown fields and wrong types are errors."""

    model_config = ConfigDict(extra="forbid", strict=True)


# --- desktop-typed arguments --------------------------------------------------------------

DesktopAction = Literal["read", "focus", "invoke", "click", "set_value", "type_text"]


@dataclass(frozen=True)
class TargetArg:
    """Marker for a window or element reference. The policy resolves it (like `PathArg`)."""

    kind: Literal["window", "element"]
    action: DesktopAction


# The shapes are fixed by the adapter: `w:<hwnd>` and `e:<hwnd>:<runtime id>`. Validating them
# here means a malformed reference is an "invalid arguments" error, not an adapter crash.
_WINDOW_REF = StringConstraints(pattern=r"^w:\d{1,20}$", max_length=24)
_ELEMENT_REF = StringConstraints(
    pattern=r"^e:\d{1,20}:-?\d{1,12}(\.-?\d{1,12}){0,30}$", max_length=400
)


class WindowRef:
    """`str` plus a `TargetArg` marker: the argument names a top-level window."""

    read = Annotated[str, TargetArg("window", "read"), _WINDOW_REF]
    focus = Annotated[str, TargetArg("window", "focus"), _WINDOW_REF]


class ElementRef:
    """`str` plus a `TargetArg` marker: the argument names a UI Automation element."""

    invoke = Annotated[str, TargetArg("element", "invoke"), _ELEMENT_REF]
    click = Annotated[str, TargetArg("element", "click"), _ELEMENT_REF]
    set_value = Annotated[str, TargetArg("element", "set_value"), _ELEMENT_REF]
    type_text = Annotated[str, TargetArg("element", "type_text"), _ELEMENT_REF]


# --- web-typed arguments ------------------------------------------------------------------

WebAction = Literal["open", "link", "click", "fill"]


@dataclass(frozen=True)
class WebArg:
    """Marker for an address the agent wrote (`url`) or an element of the page (`ref`). The policy
    resolves it (like `PathArg` and `TargetArg`): addresses are parsed and checked, references are
    looked up in the live page and turned into an identity line."""

    kind: Literal["url", "ref"]
    action: WebAction


# Element references come from `browser.read` (`e12`, or `f2e7` inside a frame).
_WEB_REF = StringConstraints(pattern=r"^(f\d{1,4})?e\d{1,7}$", max_length=16)
_WEB_URL = StringConstraints(min_length=1, max_length=500)


class WebUrl:
    """`str` plus a `WebArg` marker: an address the agent wants to open."""

    open = Annotated[str, WebArg("url", "open"), _WEB_URL]


class WebRef:
    """`str` plus a `WebArg` marker: the reference of an element on the current page."""

    link = Annotated[str, WebArg("ref", "link"), _WEB_REF]
    click = Annotated[str, WebArg("ref", "click"), _WEB_REF]
    fill = Annotated[str, WebArg("ref", "fill"), _WEB_REF]


def _marker_of(info: Any, marker_type: type) -> Any:
    """The marker of `marker_type` on a field: directly in its metadata, or on the `str` member
    of an `Optional[Annotated[str, marker]]` (Pydantic leaves the marker inside the union)."""
    for m in info.metadata:
        if isinstance(m, marker_type):
            return m
    ann = info.annotation
    if get_origin(ann) is Union or get_origin(ann) is UnionType:
        for member in get_args(ann):
            if get_origin(member) is Annotated:
                for m in member.__metadata__:
                    if isinstance(m, marker_type):
                        return m
    return None


def _is_str_or_optional_str(ann: Any) -> bool:
    if ann is str:
        return True
    if get_origin(ann) is Union or get_origin(ann) is UnionType:
        members = [a for a in get_args(ann) if a is not type(None)]
        return len(members) == 1 and (
            members[0] is str
            or (get_origin(members[0]) is Annotated and get_args(members[0])[0] is str)
        )
    return False


def _iter_marked(model: BaseModel, marker_type: type, prefix: str = "") -> Iterator[Any]:
    """Yield `(location, marker, value)` for every field carrying `marker_type`, walking nested
    models and lists of models. A `None` value (an unset optional argument) is skipped."""
    for name, info in type(model).model_fields.items():
        value = getattr(model, name)
        marker = _marker_of(info, marker_type)
        if marker is not None:
            if value is not None:
                yield f"{prefix}{name}", marker, value
        elif isinstance(value, BaseModel):
            yield from _iter_marked(value, marker_type, f"{prefix}{name}.")
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, BaseModel):
                    yield from _iter_marked(item, marker_type, f"{prefix}{name}[{i}].")


def iter_path_args(model: BaseModel, prefix: str = "") -> Iterator[tuple[str, str, str]]:
    """Yield `(location, mode, raw_value)` for every FsPath in `model`, nested ones included."""
    for loc, marker, value in _iter_marked(model, PathArg, prefix):
        yield loc, marker.mode, value


def iter_target_args(model: BaseModel, prefix: str = "") -> Iterator[tuple[str, TargetArg, str]]:
    """Yield `(location, marker, raw_ref)` for every WindowRef/ElementRef in `model`."""
    yield from _iter_marked(model, TargetArg, prefix)


def iter_web_args(model: BaseModel, prefix: str = "") -> Iterator[tuple[str, WebArg, str]]:
    """Yield `(location, marker, raw_value)` for every WebUrl/WebRef in `model`."""
    yield from _iter_marked(model, WebArg, prefix)


_PATHISH_NAME = re.compile(r"path|dir|root|src|dst|file|folder|target|dest")
_TARGETISH_NAME = re.compile(r"window|element|hwnd|handle")
_WEBISH_NAME = re.compile(r"url|uri|link|href|address|site|host|ref|page|domain")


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

    Allowed: a field-level `FsPath` (on a `str`; `FsPath.read` also optional); a
    `WindowRef`/`ElementRef` (on a `str` or an optional `str`); plain scalars, `Literal`, `Enum` and
    list/Optional of those; a `ToolArgs` subclass or `list[ToolArgs subclass]`, checked
    recursively. Everything else (tuple, dict, TypedDict, dataclass, NamedTuple, type aliases,
    `list[FsPath]`, ...) could hide a path from `iter_path_args`. Names that look like paths
    must be `FsPath`, names that look like windows or elements must be `WindowRef` or
    `ElementRef`, and names that look like addresses or page elements (`url`, `link`, `ref`, ...)
    must be `WebUrl` or `WebRef`.
    """
    problems = []
    for name, info in model.model_fields.items():
        where = f"{model.__name__}.{name}"
        ann = info.annotation
        if (path := _marker_of(info, PathArg)) is not None:
            # A path left out is a scope the tool checks itself: allowed for reading only (A310)
            if not (ann is str or (path.mode == "read" and _is_str_or_optional_str(ann))):
                problems.append(f"{where} (FsPath must be a str; a str or None only to read)")
        elif _marker_of(info, TargetArg) is not None:
            if not _is_str_or_optional_str(ann):
                problems.append(f"{where} (WindowRef/ElementRef must be a str, or a str or None)")
        elif _marker_of(info, WebArg) is not None:
            if not _is_str_or_optional_str(ann):
                problems.append(f"{where} (WebUrl/WebRef must be a str, or a str or None)")
        elif (
            _PATHISH_NAME.search(name) or _TARGETISH_NAME.search(name) or _WEBISH_NAME.search(name)
        ):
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


MAY_HAVE_RUN = "It may have been carried out. Check before trying again."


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
    """The tool stopped because of cancellation or the deadline. `reason` is the cause; `note` is
    what the owner must know about it, part of the error text (step, report and audit row)."""

    def __init__(
        self,
        reason: Literal["cancelled", "timeout"],
        data: dict[str, Any] | None = None,
        note: str = "",
    ):
        super().__init__(f"{reason}. {note}" if note else reason, data)
        self.reason = reason


# Callers that are a person (or a test) at the keyboard. Every other caller, including a value
# nobody has heard of, is treated as the model: the strict rules are the default (fail closed).
TRUSTED_CALLERS = frozenset({"cli", "ui", "test"})  # the owner


@dataclass(frozen=True)
class ToolContext:
    """Everything a tool (or the policy) may use. Tools never read settings themselves."""

    roots: tuple[Path, ...]
    cancel: CancelToken
    deadline: float  # time.monotonic() value
    caller: str  # "cli", "ui", "agent" or "test"; required, so no context is built without one
    denied: tuple[Path, ...] = ()  # always off limits (e.g. the data dir)
    # arg location -> what the policy approved: a resolved path, or a desktop target identity
    decided: Mapping[str, str] = field(default_factory=dict)
    data_dir: Path | None = None  # Ghost's own data (the screenshot folder lives here)
    desktop_factory: Callable[[], DesktopAdapter] | None = None  # lazy: built on first use
    ghost_pids: frozenset[int] = frozenset()  # this process and its ancestors (desktop policy)
    # GHOST_DESKTOP_APPS, normalised (empty: no desktop input at all, and no desktop reads for
    # the agent)
    desktop_apps: frozenset[str] = frozenset()
    # The tools the agent may call (empty: none). Checked by the policy, so a model that names a
    # registered tool the loop did not offer is still refused.
    agent_tools: frozenset[str] = frozenset()
    # The browser's per-task state: its session, the approved sites, the "private data was read"
    # flag. None: no browser at all (every browser tool is denied).
    web: WebState | None = None
    # `LLM.describe` when GHOST_VISION is on (D42), else None: a tool that uploads a picture is
    # refused by the policy without it, and no vision request can be built.
    vision: Callable[[bytes, str, str], VisionReply] | None = None
    # Ghost's memory (Phase 7), or None when GHOST_MEMORY is off (or the file could not be opened):
    # the policy then refuses every memory tool. Only the memory tools read it; the policy tests
    # `is None` and never reads what is in it (D51).
    memory: MemoryStore | None = None
    # The owner's connected services (9c). Host only; None: the policy refuses the mcp tools.
    mcp: Services | None = None
    audit: AuditLog | None = None  # for the one change a tool records itself (a changed tool)
    task_id: str | None = None  # the agent's task (backups of replaced files are kept under it)
    # Reads a PDF, Word or Excel document in the reader box (D80); it says itself when it cannot.
    documents: Reader | None = None
    # The lines the owner said yes to, for a tool that must compare with them again (A173)
    approved: tuple[str, ...] = ()

    @property
    def is_agent(self) -> bool:
        return self.caller not in TRUSTED_CALLERS

    def desktop(self) -> DesktopAdapter:
        if self.desktop_factory is None:
            raise ToolError("no desktop adapter is configured")
        return self.desktop_factory()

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
        write: bool = False,
    ) -> Path:
        """Scope-check and resolve `raw`. With `loc`, also require that the result is the same
        path the policy approved (closes the check/use gap, risk R5)."""
        path = resolve_in_roots(
            raw,
            self.roots,
            must_exist=must_exist,
            denied=self.denied,
            move_source=move_source,
            write=write,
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
# Who refused: the deterministic policy (or a re-check inside a tool), the person at the prompt,
# or nobody answered the prompt (timeout, no console). The agent loop stops on the last one.
DeniedBy = Literal["policy", "user", "timeout"]


class Observation(BaseModel):
    """The only thing the executor returns. Exceptions never escape `execute()`."""

    ok: bool
    tool: str
    status: Status
    data: dict[str, Any] = {}
    error: str | None = None
    verified: bool | None = None  # None: nothing to verify
    audit_id: int | None = None
    denied_by: DeniedBy | None = None  # set only when status == "denied"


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
    # True: the `describe` lines are the details of ONE operation (the question says "Approve?",
    # not "Approve all N operations?"). The browser tools use it: a form fill is one step.
    single_operation: bool = False
    # True: the result carries the text of a web page, which goes to the LLM provider when the agent
    # asked. The approval text says so (the browser tools that load a page).
    sends_page_text: bool = False
    # True: the tool sends a picture of the screen to the vision model (D43). The policy asks for
    # EVERY caller (a person at the CLI too), never batches it, and refuses it when vision is off.
    uploads_image: bool = False
    # For a tool given a rule instead of a list (D79): works out every path the call would touch,
    # as a `ToolArgs` of `FsPath` fields, plus facts for the question. The policy calls it (with the
    # resolved arguments), checks each path like an argument and adds them as `plan.*` to
    # `Decision.paths`, before the question and again at commit. `ToolError`: nothing is offered.
    expand: (
        Callable[[Any, ToolContext, Mapping[str, str]], tuple[ToolArgs, dict[str, str]]] | None
    ) = None

    def __post_init__(self) -> None:
        if self.risk >= RiskTier.R2 and (self.verify is None or self.describe is None):
            raise ValueError(f"{self.name}: R2+ tools must define verify and describe")
        if self.uploads_image and self.describe is None:
            raise ValueError(f"{self.name}: a tool that uploads a picture must define describe")


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.name}")
        if not (isinstance(tool.args_model, type) and issubclass(tool.args_model, ToolArgs)):
            raise ValueError(f"{tool.name}: args_model must subclass ToolArgs")
        if bad := unmarked_path_fields(tool.args_model):
            raise ValueError(
                f"{tool.name}: path-like fields must be FsPath, window/element-like fields "
                f"WindowRef/ElementRef: {bad}"
            )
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
