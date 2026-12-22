"""The desktop adapter seam: models, the `DesktopAdapter` protocol and the factory.

Everything platform-neutral (the tools, the policy) talks only to this protocol. The Windows
implementation lives in `windows.py`, the only module that imports `uiautomation` and `mss`.

Coordinates: every `Rect` is in **physical pixels in virtual-desktop coordinates**, paired with
a monitor index (the rule from CLAUDE.md). References (`w:<hwnd>`, `e:<hwnd>:<runtime id>`) are
plain strings that survive a process restart, because each `ghost run-tool` is a new process.

Titles, names and values are *untrusted text* (any app can name a button "ignore previous
instructions"). They are length-capped here; prompts print them through `printable()`, and the
LLM phase will wrap them as untrusted data.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, Field

from ghost.platform import Monitor, PlatformInfo, detect_platform

if TYPE_CHECKING:
    from ghost.tools.base import ToolContext

TEXT_CAP = 200  # longest title / name / value we hand out
Pattern = Literal["invoke", "value", "toggle", "text"]


def clip(text: str, limit: int = TEXT_CAP) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Rect(BaseModel):
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def centre(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2

    @property
    def empty(self) -> bool:
        return self.width <= 0 or self.height <= 0


def monitor_at(x: int, y: int, monitors: Sequence[Monitor]) -> int | None:
    """Index of the monitor containing the physical point, or None if it is off every monitor."""
    for m in monitors:
        if m.x <= x < m.x + m.width and m.y <= y < m.y + m.height:
            return m.index
    return None


def is_target_or_inside(hit: ElementInfo | None, ref: str) -> bool:
    """Occlusion test: is what `element_at` found the target, or one of its descendants?"""
    return hit is not None and (hit.ref == ref or ref in hit.ancestor_refs)


class WindowInfo(BaseModel):
    ref: str
    title: str
    class_name: str
    pid: int
    process_name: str  # "" when the process could not be opened (e.g. elevated)
    rect: Rect
    monitor: int | None
    is_foreground: bool
    # True when the window contains a shell file browser (an Open/Save/folder dialog): it
    # browses the whole disk, so the policy refuses input there. Required, so that every
    # adapter must answer; one that cannot tell must say True (fail closed).
    hosts_shell_browser: bool


class ElementInfo(BaseModel):
    ref: str
    window_ref: str
    control_type: str
    name: str
    automation_id: str
    class_name: str
    pid: int
    process_name: str
    rect: Rect
    monitor: int | None
    enabled: bool
    focusable: bool
    is_password: bool
    # True when reading `IsPassword` failed: the answer "not a password" is a guess. Only the
    # picture's masking uses it (A120); it is not part of any tool's output.
    password_unknown: bool = Field(default=False, exclude=True)
    patterns: list[Pattern] = Field(default_factory=list)
    value: str | None = None  # None for password fields; capped at TEXT_CAP characters
    depth: int = 0  # position in a `ui_tree` result
    # UI Automation class names from the top-level window down to this element (inclusive). For
    # an element backed by a window handle this is its Win32 class. The policy denies input if
    # a shared shell component (the address bar) or a console is anywhere in this chain.
    host_classes: list[str] = Field(default_factory=list)
    # Set only on the stub that `ui_tree` shows in place of an owned top-level window it did not
    # descend into: the `w:` ref to call `ui_tree` on. A stub has no name, value or children.
    owned_window: str | None = None
    ancestor_refs: list[str] = Field(default_factory=list)  # nearest first; `element_at` only


class ShotInfo(BaseModel):
    path: str
    width: int
    height: int
    monitor: int | None
    rect: Rect


class StackEntry(BaseModel):
    """One window of the screen's stacking order (`DesktopAdapter.stacking`): what a picture of
    another window must be masked against (D43). Untitled windows (menus, tooltips, overlays) are
    included, which `WindowInfo` lists leave out."""

    ref: str
    pid: int  # 0: the owner could not be determined (such a window is never "the target's")
    process_name: str
    class_name: str
    rect: Rect
    # The window that owns this one (a dialog's or a pop-up's owner), as a `w:` ref; None if it
    # has no owner. A picture keeps a window of the target's process only if the chain of owners
    # leads to the target (A113).
    owner: str | None = None


class DesktopAdapter(Protocol):
    """What a platform must provide. Every method raises `ToolError` on an expected failure."""

    def monitors(self) -> list[Monitor]: ...
    def dpi_awareness(self) -> str: ...
    def windows(self) -> list[WindowInfo]: ...
    def window(self, ref: str) -> WindowInfo: ...  # raises if gone
    def ui_tree(
        self, ref: str, max_depth: int, max_nodes: int, check: Callable[[], None]
    ) -> list[ElementInfo]: ...
    def element(self, ref: str) -> ElementInfo: ...  # re-find by ref; raises if gone
    def element_at(self, x: int, y: int) -> ElementInfo | None: ...
    def screenshot(self, monitor: int | None, window: str | None, dest: Path) -> ShotInfo: ...
    # Every visible, non-cloaked, non-minimised top-level window, topmost first (Phase 5, D43).
    def stacking(self) -> list[StackEntry]: ...
    # The raw pixels of a screen rectangle: `width * height * 3` bytes of RGB, rows top to bottom.
    def grab(self, rect: Rect) -> bytes: ...
    def focus(self, window_ref: str) -> None: ...
    def foreground(self) -> WindowInfo | None: ...
    def invoke(self, ref: str) -> None: ...
    def click(self, ref: str, x: int, y: int) -> None: ...  # left click at a point already checked
    def set_value(self, ref: str, text: str) -> None: ...
    def type_text(self, ref: str, text: str, ctx: ToolContext) -> int: ...  # chars typed
    def read_value(self, ref: str) -> str | None: ...


def adapter_for(info: PlatformInfo) -> DesktopAdapter:
    """Pick the adapter for a detected platform. The only place that branches on it."""
    if info.desktop_adapter == "windows":
        from ghost.tools.desktop.windows import WindowsAdapter

        return WindowsAdapter()
    from ghost.tools.desktop.unsupported import UnsupportedAdapter

    return UnsupportedAdapter(info.desktop_note or f"no desktop adapter for {info.os}")


@functools.cache
def get_adapter() -> DesktopAdapter:
    """The adapter for this machine, built once on first use (not at import or CLI start-up)."""
    return adapter_for(detect_platform(query_monitors=False))
