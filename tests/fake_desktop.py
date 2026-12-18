"""An in-memory `DesktopAdapter` for the platform-neutral tests (no desktop is touched)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ghost.platform import Monitor
from ghost.tools.base import Interrupted, ToolContext, ToolError
from ghost.tools.desktop import ElementInfo, Rect, ShotInfo, WindowInfo

MONITOR = Monitor(
    index=0, name="FAKE1", x=0, y=0, width=1920, height=1080, scale=1.25, primary=True
)
WIN_RECT = Rect(left=100, top=100, right=900, bottom=700)
EDIT_RECT = Rect(left=120, top=140, right=880, bottom=680)


def make_window(
    ref: str = "w:1",
    title: str = "Untitled - Notes",
    process: str = "notes",
    pid: int = 100,
    class_name: str = "NotesWindow",
    **kw: Any,
) -> WindowInfo:
    base = {
        "ref": ref,
        "title": title,
        "class_name": class_name,
        "pid": pid,
        "process_name": process,
        "rect": WIN_RECT,
        "monitor": 0,
        "is_foreground": False,
        "hosts_shell_browser": False,
    }
    return WindowInfo(**(base | kw))


def make_element(
    ref: str = "e:1:42.1",
    window: str = "w:1",
    control_type: str = "Edit",
    name: str = "Text editor",
    process: str = "notes",
    pid: int = 100,
    **kw: Any,
) -> ElementInfo:
    base = {
        "ref": ref,
        "window_ref": window,
        "control_type": control_type,
        "name": name,
        "automation_id": "15",
        "class_name": "Edit",
        "pid": pid,
        "process_name": process,
        "rect": EDIT_RECT,
        "monitor": 0,
        "enabled": True,
        "focusable": True,
        "is_password": False,
        "patterns": ["value", "invoke"],
        "value": "",
        "host_classes": ["NotesWindow", "Edit"],
    }
    return ElementInfo(**(base | kw))


class FakeAdapter:
    """Windows and elements are plain dicts the test edits; calls are recorded in `calls`."""

    def __init__(self) -> None:
        self.win: dict[str, WindowInfo] = {}
        self.els: dict[str, ElementInfo] = {}
        self.values: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.at: dict[tuple[int, int], ElementInfo | None] = {}  # forced element_at answers
        self.foreground_ref: str | None = None
        self.focus_works = True
        self.type_stops_after: int | None = None  # chunks typed before focus is "lost"
        self.readable = True
        self.on_chunk: Any = None  # called before each typed chunk (a test hook)
        self.shot_bytes = b"\x89PNG fake"

    # -- builders ---------------------------------------------------------------------------

    def add_window(self, **kw: Any) -> WindowInfo:
        w = make_window(**kw)
        self.win[w.ref] = w
        return w

    def add_element(self, **kw: Any) -> ElementInfo:
        e = make_element(**kw)
        self.els[e.ref] = e
        self.values.setdefault(e.ref, e.value or "")
        return e

    # -- the protocol -----------------------------------------------------------------------

    def monitors(self) -> list[Monitor]:
        return [MONITOR]

    def dpi_awareness(self) -> str:
        return "per-monitor"

    def windows(self) -> list[WindowInfo]:
        return list(self.win.values())

    def window(self, ref: str) -> WindowInfo:
        if ref not in self.win:
            raise ToolError("window not found")
        return self.win[ref]

    def ui_tree(self, ref: str, max_depth: int, max_nodes: int, check: Any) -> list[ElementInfo]:
        self.window(ref)
        out = []
        for e in self.els.values():
            if e.window_ref == ref and len(out) < max_nodes:
                check()
                out.append(e)
        return out

    def element(self, ref: str) -> ElementInfo:
        if ref not in self.els:
            raise ToolError("element not found; call desktop.ui_tree again for fresh references")
        return self.els[ref]

    def element_at(self, x: int, y: int) -> ElementInfo | None:
        if (x, y) in self.at:
            return self.at[(x, y)]
        hits = [
            e
            for e in self.els.values()
            if e.rect.left <= x < e.rect.right and e.rect.top <= y < e.rect.bottom
        ]
        return min(hits, key=lambda e: e.rect.width * e.rect.height, default=None)

    def screenshot(self, monitor: int | None, window: str | None, dest: Path) -> ShotInfo:
        self.calls.append(("screenshot", str(monitor), str(window)))
        dest.write_bytes(self.shot_bytes)
        rect = self.window(window).rect if window else Rect(left=0, top=0, right=1920, bottom=1080)
        return ShotInfo(
            path=str(dest), width=rect.width, height=rect.height, monitor=monitor, rect=rect
        )

    def focus(self, window_ref: str) -> None:
        self.window(window_ref)
        self.calls.append(("focus", window_ref))
        if self.focus_works:
            self.foreground_ref = window_ref

    def foreground(self) -> WindowInfo | None:
        return self.win.get(self.foreground_ref) if self.foreground_ref else None

    def invoke(self, ref: str) -> None:
        self.calls.append(("invoke", ref))

    def click(self, ref: str, x: int, y: int) -> None:
        self.calls.append(("click", ref, str(x), str(y)))

    def set_value(self, ref: str, text: str) -> None:
        self.calls.append(("set_value", ref, text))
        self.values[ref] = text

    def type_text(self, ref: str, text: str, ctx: ToolContext) -> int:
        self.calls.append(("type_text", ref, text))
        typed = 0
        for n, i in enumerate(range(0, len(text), 32)):
            if self.on_chunk:
                self.on_chunk()
            try:
                ctx.check()
            except Interrupted as e:  # the real adapter also reports how much was typed
                raise Interrupted(e.reason, {"typed": typed, "total": len(text)}) from None
            if self.type_stops_after is not None and n >= self.type_stops_after:
                raise ToolError(
                    f"focus left the target element after {typed} of {len(text)} characters",
                    {"typed": typed, "total": len(text)},
                )
            chunk = text[i : i + 32]
            self.values[ref] = self.values.get(ref, "") + chunk
            typed += len(chunk)
        return typed

    def read_value(self, ref: str) -> str | None:
        return self.values.get(ref) if self.readable else None
