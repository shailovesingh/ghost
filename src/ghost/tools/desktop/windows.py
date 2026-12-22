"""The Windows desktop adapter: UI Automation (`uiautomation`), screenshots (`mss`) and a little
Win32 through ctypes.

This is the only module that imports `uiautomation` or `mss`, and both are imported lazily, so
the module itself imports on any OS (the pure helpers are unit-tested everywhere).

DPI: `WindowsAdapter()` makes the process per-monitor DPI aware *before* importing
`uiautomation` (which would set it itself on import). Every rectangle is therefore in physical
pixels. COM: UI Automation objects live on the thread that created them; the executor runs
tools on the calling thread, so nothing here crosses threads.

References: `w:<hwnd>` for a top-level window, `e:<hwnd>:<runtime id joined by '.'>` for an
element. They are plain strings, so they survive across `ghost run-tool` processes; an element
is found again by walking its window's tree and matching the UIA runtime id.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import re
import time
from collections.abc import Callable, Iterator
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ghost.platform import Monitor, detect_platform, dpi_awareness, ensure_dpi_awareness
from ghost.tools.base import Interrupted, ToolError
from ghost.tools.desktop import (
    TEXT_CAP,
    ElementInfo,
    Rect,
    ShotInfo,
    StackEntry,
    WindowInfo,
    clip,
    is_target_or_inside,
    monitor_at,
)

if TYPE_CHECKING:
    from ghost.tools.base import ToolContext

CHUNK = 32  # characters typed between focus checks
_FIND_MAX_DEPTH = 16  # bounds for re-finding an element by runtime id
_FIND_MAX_NODES = 5000
_READ_CAP = 200_000
_ANCESTOR_CAP = 40
_BROWSER_CLASSES = frozenset({"shelldll_defview", "address band root"})  # lower case
_BROWSER_SCAN_CAP = 5000  # descendant windows examined; a window with more counts as a browser

_WINDOW_REF = re.compile(r"^w:(\d{1,20})$")
_ELEMENT_REF = re.compile(r"^e:(\d{1,20}):(-?\d{1,12}(?:\.-?\d{1,12}){0,30})$")


# --- pure helpers (testable without Windows) ------------------------------------------------


def escape_sendkeys(text: str) -> str:
    """Make `text` literal for `uiautomation.SendKeys`.

    SendKeys reads `{Name}` as a key press (`{Win}r` presses Win+R, `{Ctrl}`, `{Delete}` ...),
    and `{}` as an error. Only `{` starts that syntax: `(` and `)` are special only after a held
    key such as `{Ctrl}`, which can no longer start. So escaping the braces is enough: `{` is
    written `{{}` and `}` is written `{}}` (the library's own forms). A newline becomes the
    Enter key. Verified against the library's parser by a test that records what it would send.
    """
    out: list[str] = []
    for ch in text:
        if ch == "{":
            out.append("{{}")
        elif ch == "}":
            out.append("{}}")
        elif ch == "\n":
            out.append("{Enter}")
        else:
            out.append(ch)
    return "".join(out)


def chunks(text: str, size: int = CHUNK) -> Iterator[str]:
    for i in range(0, len(text), size):
        yield text[i : i + size]


def normalise_newlines(text: str) -> str:
    """Edit controls report line breaks as CRLF (or CR); compare with LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def window_ref(hwnd: int) -> str:
    return f"w:{hwnd}"


def element_ref(hwnd: int, runtime_id: list[int] | tuple[int, ...]) -> str:
    return f"e:{hwnd}:{'.'.join(str(i) for i in runtime_id)}"


def parse_window_ref(ref: str) -> int:
    m = _WINDOW_REF.match(ref)
    if not m:
        raise ToolError(f"invalid window reference: {ref!r}")
    return int(m.group(1))


def parse_element_ref(ref: str) -> tuple[int, str]:
    m = _ELEMENT_REF.match(ref)
    if not m:
        raise ToolError(f"invalid element reference: {ref!r}")
    return int(m.group(1)), m.group(2)


# --- Win32 through ctypes ------------------------------------------------------------------

_GA_ROOT = 2
_GW_OWNER = 4
_SW_RESTORE = 9
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004


class _Win32:
    """The few Win32 calls the adapter needs, with argument types declared on private DLL
    handles (so they don't change the prototypes other libraries rely on)."""

    def __init__(self) -> None:
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        k = self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        d = self.dwmapi = ctypes.WinDLL("dwmapi")
        H, B, UI = wintypes.HWND, wintypes.BOOL, wintypes.UINT
        # Built here, not at import time: `ctypes.WINFUNCTYPE` exists only on Windows.
        self._enum_proc = ctypes.WINFUNCTYPE(B, H, wintypes.LPARAM)
        u.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        u.EnumWindows.restype = B
        for name in ("IsWindow", "IsWindowVisible", "IsIconic", "SetForegroundWindow"):
            fn = getattr(u, name)
            fn.argtypes, fn.restype = [H], B
        u.EnumChildWindows.argtypes = [H, self._enum_proc, wintypes.LPARAM]
        u.EnumChildWindows.restype = B
        u.GetAncestor.argtypes, u.GetAncestor.restype = [H, UI], H
        u.GetWindow.argtypes, u.GetWindow.restype = [H, UI], H
        u.GetForegroundWindow.argtypes, u.GetForegroundWindow.restype = [], H
        u.ShowWindow.argtypes, u.ShowWindow.restype = [H, ctypes.c_int], B
        u.GetWindowTextLengthW.argtypes, u.GetWindowTextLengthW.restype = [H], ctypes.c_int
        u.GetWindowTextW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetWindowRect.argtypes, u.GetWindowRect.restype = [H, ctypes.POINTER(wintypes.RECT)], B
        u.SetCursorPos.argtypes, u.SetCursorPos.restype = [ctypes.c_int, ctypes.c_int], B
        u.GetCursorPos.argtypes, u.GetCursorPos.restype = [ctypes.POINTER(wintypes.POINT)], B
        u.mouse_event.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_size_t,
        ]
        u.mouse_event.restype = None
        k.OpenProcess.argtypes = [wintypes.DWORD, B, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k.QueryFullProcessImageNameW.restype = B
        k.CloseHandle.argtypes, k.CloseHandle.restype = [wintypes.HANDLE], B
        d.DwmGetWindowAttribute.argtypes = [H, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        d.DwmGetWindowAttribute.restype = ctypes.c_long

    # -- windows --------------------------------------------------------------------------

    def top_level_windows(self) -> list[int]:
        found: list[int] = []

        def collect(hwnd: int, _lparam: int) -> bool:
            found.append(hwnd)
            return True

        self.user32.EnumWindows(self._enum_proc(collect), 0)
        return found

    def hosts_shell_browser(self, hwnd: int) -> bool:
        """Does the top-level window contain a shell file browser (descendant window of class
        `SHELLDLL_DefView` or `Address Band Root`)? Bounded, and True whenever the answer is in
        doubt: too many windows, an error inside the scan, or a window that vanished."""
        state = {"seen": 0, "hit": False}

        def visit(child: int, _lparam: int) -> bool:
            # ctypes swallows an exception raised in a callback and just stops the scan, so
            # anything that goes wrong here is recorded as a hit before it can be lost.
            state["hit"] = True
            state["seen"] += 1
            if state["seen"] <= _BROWSER_SCAN_CAP:
                found = self.class_name(child).lower() in _BROWSER_CLASSES
                state["hit"] = found
                return not found
            return False  # too big to vouch for

        self.user32.EnumChildWindows(hwnd, self._enum_proc(visit), 0)
        return state["hit"] or not self.exists(hwnd)

    def exists(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindow(hwnd))

    def is_top_level(self, hwnd: int) -> bool:
        return self.user32.GetAncestor(hwnd, _GA_ROOT) == hwnd

    def owner_of(self, hwnd: int) -> int:
        return self.user32.GetWindow(hwnd, _GW_OWNER) or 0

    def root_of(self, hwnd: int) -> int:
        return self.user32.GetAncestor(hwnd, _GA_ROOT) or 0

    def cloaked(self, hwnd: int) -> bool:
        value = wintypes.DWORD()
        hr = self.dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
        )
        return hr == 0 and value.value != 0

    def title(self, hwnd: int) -> str:
        length = self.user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        self.user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    def class_name(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def pid(self, hwnd: int) -> int:
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def process_name(self, pid: int) -> str:
        """Executable name without `.exe`, or "" if the process can't be opened (elevated)."""
        handle = self.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            name = Path(buf.value).name
            return name[:-4] if name.lower().endswith(".exe") else name
        finally:
            self.kernel32.CloseHandle(handle)

    def rect(self, hwnd: int) -> Rect:
        r = wintypes.RECT()
        hr = self.dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)
        )
        if hr != 0:
            self.user32.GetWindowRect(hwnd, ctypes.byref(r))
        return Rect(left=r.left, top=r.top, right=r.right, bottom=r.bottom)

    def foreground_root(self) -> int:
        hwnd = self.user32.GetForegroundWindow()
        return self.root_of(hwnd) if hwnd else 0

    def bring_to_front(self, hwnd: int) -> None:
        if self.user32.IsIconic(hwnd):
            self.user32.ShowWindow(hwnd, _SW_RESTORE)
        self.user32.SetForegroundWindow(hwnd)  # may be refused by Windows; callers verify

    def click_at(self, x: int, y: int) -> None:
        if not self.user32.SetCursorPos(x, y):
            raise ToolError("could not move the mouse pointer (is the desktop locked?)")
        point = wintypes.POINT()
        self.user32.GetCursorPos(ctypes.byref(point))
        if (point.x, point.y) != (x, y):
            raise ToolError(f"the pointer is at ({point.x},{point.y}), not ({x},{y}); not clicking")
        self.user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)  # at the current position
        time.sleep(0.05)
        self.user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


# --- the adapter ---------------------------------------------------------------------------


class WindowsAdapter:
    def __init__(self) -> None:
        ensure_dpi_awareness()  # before uiautomation: it sets DPI awareness itself on import
        logging.getLogger("comtypes").setLevel(logging.WARNING)  # its INFO chatter is not ours
        import comtypes
        import uiautomation

        if dpi_awareness() != "per-monitor":
            raise ToolError(f"DPI awareness is {dpi_awareness()!r}, expected per-monitor")
        self._auto = uiautomation
        self._com_error = comtypes.COMError
        self._w = _Win32()

    # -- plumbing -------------------------------------------------------------------------

    @contextlib.contextmanager
    def _ui(self) -> Iterator[None]:
        """Turn a COM failure (an element vanished mid-call, access denied) into a ToolError."""
        try:
            yield
        except self._com_error as e:
            raise ToolError(f"UI Automation call failed: {e}") from None

    def _process_name(self, pid: int) -> str:
        # Never cached: Windows reuses pids, and a stale name would make every name rule in
        # security/desktop.py judge a new process by the name of a dead one.
        return self._w.process_name(pid)

    def _children(self, control: Any, hwnd: int) -> tuple[list[Any], list[int]]:
        """`(children to walk, handles of owned windows skipped)`. A child that is a *different
        top-level window* (an owned dialog or popup, possibly of another process: UI Automation
        lists those under their owner) is not walked into: it is reachable only through its own
        `w:` reference, where the per-window deny rules are applied to it. `ui_tree` shows the
        skipped ones as stubs so that they can still be found."""
        kept: list[Any] = []
        owned: list[int] = []
        for child in control.GetChildren():
            handle = child.NativeWindowHandle
            if handle and handle != hwnd and self._w.is_top_level(handle):
                owned.append(handle)
            else:
                kept.append(child)
        return kept, owned

    def _ancestor_classes(self, control: Any, hwnd: int) -> list[str]:
        """UIA class names from the top-level window down to `control` (inclusive), found by
        walking up (bounded). The policy reads this chain: see `ElementInfo.host_classes`.
        A partial chain would be trusted, so a walk that does not reach the window is an error."""
        chain: list[str] = []
        node = control
        for _ in range(_ANCESTOR_CAP):
            chain.append(clip(node.ClassName))
            if node.NativeWindowHandle == hwnd:
                return chain[::-1]
            node = node.GetParentControl()
            if node is None:
                break
        raise ToolError("could not trace the element to its window")

    def _top_hwnd(self, ref: str) -> int:
        hwnd = parse_window_ref(ref)
        if not self._w.exists(hwnd):
            raise ToolError("window not found")
        if not self._w.is_top_level(hwnd):
            raise ToolError("not a top-level window")
        return hwnd

    def _window_info(self, hwnd: int, monitors: list[Monitor], foreground: int) -> WindowInfo:
        w = self._w
        pid = w.pid(hwnd)
        rect = w.rect(hwnd)
        return WindowInfo(
            ref=window_ref(hwnd),
            title=clip(w.title(hwnd)),
            class_name=clip(w.class_name(hwnd)),
            pid=pid,
            process_name=self._process_name(pid),
            rect=rect,
            monitor=None if rect.empty else monitor_at(*rect.centre, monitors),
            is_foreground=hwnd == foreground,
            hosts_shell_browser=w.hosts_shell_browser(hwnd),
        )

    def _window_control(self, hwnd: int) -> Any:
        with self._ui():
            control = self._auto.ControlFromHandle(hwnd)
        if control is None:
            raise ToolError("window not found")
        return control

    def _info(
        self,
        control: Any,
        hwnd: int,
        monitors: list[Monitor],
        depth: int = 0,
        value: bool = True,
        parent_classes: list[str] | None = None,
    ) -> ElementInfo:
        """Read an element's properties. A property that raises (the element may be vanishing,
        or the provider is buggy) falls back to an empty value rather than failing the walk."""

        def get(read: Callable[[], Any], default: Any) -> Any:
            try:
                return read()
            except self._com_error:
                return default

        a = self._auto
        pid = get(lambda: control.ProcessId, 0)
        r = get(lambda: control.BoundingRectangle, None)
        rect = (
            Rect(left=r.left, top=r.top, right=r.right, bottom=r.bottom)
            if r
            else Rect(left=0, top=0, right=0, bottom=0)
        )
        patterns = [
            name
            for name, prop in (
                ("invoke", a.PropertyId.IsInvokePatternAvailableProperty),
                ("value", a.PropertyId.IsValuePatternAvailableProperty),
                ("toggle", a.PropertyId.IsTogglePatternAvailableProperty),
                ("text", a.PropertyId.IsTextPatternAvailableProperty),
            )
            if get(lambda prop=prop: control.GetPropertyValue(prop), False)
        ]
        try:
            is_password, password_unknown = bool(control.IsPassword), False
        except self._com_error:
            is_password, password_unknown = False, True  # the picture treats an Edit as one (A120)
        class_name = clip(get(lambda: control.ClassName, ""))
        return ElementInfo(
            ref=element_ref(hwnd, get(control.GetRuntimeId, [])),
            window_ref=window_ref(hwnd),
            control_type=str(get(lambda: control.ControlTypeName, "Unknown")).removesuffix(
                "Control"
            ),
            name=clip(get(lambda: control.Name, "")),
            automation_id=clip(get(lambda: control.AutomationId, "")),
            class_name=class_name,
            pid=pid,
            process_name=self._process_name(pid) if pid else "",
            rect=rect,
            monitor=None if rect.empty else monitor_at(*rect.centre, monitors),
            enabled=bool(get(lambda: control.IsEnabled, False)),
            focusable=bool(get(lambda: control.IsKeyboardFocusable, False)),
            is_password=is_password,
            password_unknown=password_unknown,
            patterns=patterns,
            value=None if (is_password or not value) else self._peek_value(control, patterns),
            depth=depth,
            host_classes=[*(parent_classes or []), class_name],
        )

    def _owned_stub(self, owner_hwnd: int, owned_hwnd: int, depth: int) -> ElementInfo:
        """What `ui_tree` shows for a skipped owned window: its type and `w:` ref, nothing else."""
        return ElementInfo(
            ref="",
            window_ref=window_ref(owner_hwnd),
            control_type="Window",
            name="",
            automation_id="",
            class_name="",
            pid=0,
            process_name="",
            rect=Rect(left=0, top=0, right=0, bottom=0),
            monitor=None,
            enabled=False,
            focusable=False,
            is_password=False,
            depth=depth,
            owned_window=window_ref(owned_hwnd),
        )

    def _peek_value(self, control: Any, patterns: list[str]) -> str | None:
        try:
            if "value" in patterns:
                pattern = self._pattern(control, "ValuePattern")
                return clip(normalise_newlines(pattern.Value)) if pattern else None
            if "text" in patterns:
                pattern = self._pattern(control, "TextPattern")
                if pattern:
                    return clip(normalise_newlines(pattern.DocumentRange.GetText(TEXT_CAP + 1)))
        except self._com_error:
            pass
        return None

    def _pattern(self, control: Any, name: str) -> Any:
        """The control's pattern, or None. (`GetValuePattern` and friends exist only on some
        control subclasses; `GetPattern` works on all.)"""
        return control.GetPattern(getattr(self._auto.PatternId, name))

    def _find(self, ref: str) -> tuple[Any, int]:
        """Find the live control behind an element ref by walking its window (bounded)."""
        hwnd, wanted = parse_element_ref(ref)
        if not self._w.exists(hwnd) or not self._w.is_top_level(hwnd):
            raise ToolError("element not found (its window is gone)")
        stack = [(self._window_control(hwnd), 0)]
        seen = 0
        with self._ui():
            while stack:
                control, depth = stack.pop()
                seen += 1
                if ".".join(map(str, control.GetRuntimeId())) == wanted:
                    return control, hwnd
                if seen >= _FIND_MAX_NODES:
                    break
                if depth < _FIND_MAX_DEPTH:
                    stack.extend((c, depth + 1) for c in reversed(self._children(control, hwnd)[0]))
        raise ToolError("element not found; call desktop.ui_tree again for fresh references")

    # -- the adapter interface ------------------------------------------------------------

    def monitors(self) -> list[Monitor]:
        return detect_platform().monitors or []

    def dpi_awareness(self) -> str:
        return dpi_awareness()

    def windows(self) -> list[WindowInfo]:
        monitors, foreground = self.monitors(), self._w.foreground_root()
        out = []
        for hwnd in self._w.top_level_windows():
            if not self._w.user32.IsWindowVisible(hwnd) or self._w.cloaked(hwnd):
                continue
            if not self._w.title(hwnd):
                continue
            out.append(self._window_info(hwnd, monitors, foreground))
        return out

    def window(self, ref: str) -> WindowInfo:
        hwnd = self._top_hwnd(ref)
        return self._window_info(hwnd, self.monitors(), self._w.foreground_root())

    def ui_tree(
        self, ref: str, max_depth: int, max_nodes: int, check: Callable[[], None]
    ) -> list[ElementInfo]:
        hwnd = self._top_hwnd(ref)
        monitors = self.monitors()
        out: list[ElementInfo] = []
        # entries: (control, depth, classes above it) or (owned window handle, depth, None)
        stack: list[tuple[Any, int, list[str] | None]] = [(self._window_control(hwnd), 0, [])]
        with self._ui():
            while stack and len(out) < max_nodes:
                check()
                control, depth, above = stack.pop()
                if above is None:
                    out.append(self._owned_stub(hwnd, control, depth))
                    continue
                info = self._info(control, hwnd, monitors, depth, parent_classes=above)
                out.append(info)
                if depth < max_depth:
                    kept, owned = self._children(control, hwnd)
                    stack.extend((h, depth + 1, None) for h in reversed(owned))
                    stack.extend((c, depth + 1, info.host_classes) for c in reversed(kept))
        return out

    def element(self, ref: str) -> ElementInfo:
        control, hwnd = self._find(ref)
        with self._ui():
            return self._info(
                control,
                hwnd,
                self.monitors(),
                parent_classes=self._ancestor_classes(control, hwnd)[:-1],
            )

    def element_at(self, x: int, y: int) -> ElementInfo | None:
        with self._ui():
            control = self._auto.ControlFromPoint(x, y)
            if control is None:
                return None
            top = control.GetTopLevelControl()
            if top is None:
                return None
            hwnd = top.NativeWindowHandle
            info = self._info(control, hwnd, self.monitors(), value=False)
            ancestors: list[str] = []
            parent = control.GetParentControl()
            while parent is not None and len(ancestors) < _ANCESTOR_CAP:
                ancestors.append(element_ref(hwnd, parent.GetRuntimeId()))
                if parent.NativeWindowHandle == hwnd:  # reached the top-level window
                    break
                parent = parent.GetParentControl()
            info.ancestor_refs = ancestors
            return info

    def screenshot(self, monitor: int | None, window: str | None, dest: Path) -> ShotInfo:
        import mss
        import mss.tools

        monitors = self.monitors()
        if window is not None:
            hwnd = self._top_hwnd(window)
            if self._w.user32.IsIconic(hwnd):
                raise ToolError("window is minimized")
            info = self._window_info(hwnd, monitors, self._w.foreground_root())
            if info.monitor is None:
                raise ToolError("window is not on any monitor")
            home, r = monitors[info.monitor], info.rect
            # Clip to the monitor holding the window's centre: the capture is a region of the
            # screen, so anything overlapping the window is in the picture too.
            region = Rect(
                left=max(r.left, home.x),
                top=max(r.top, home.y),
                right=min(r.right, home.x + home.width),
                bottom=min(r.bottom, home.y + home.height),
            )
            index: int | None = info.monitor
        else:
            chosen = next((m for m in monitors if m.index == monitor), None)
            if chosen is None:
                raise ToolError(f"no such monitor: {monitor}")
            region = Rect(
                left=chosen.x,
                top=chosen.y,
                right=chosen.x + chosen.width,
                bottom=chosen.y + chosen.height,
            )
            index = chosen.index
        with mss.MSS() as sct:
            shot = sct.grab(
                {
                    "left": region.left,
                    "top": region.top,
                    "width": region.width,
                    "height": region.height,
                }
            )
            mss.tools.to_png(shot.rgb, shot.size, output=dest)
        return ShotInfo(
            path=str(dest), width=shot.width, height=shot.height, monitor=index, rect=region
        )

    def stacking(self) -> list[StackEntry]:
        """Every window that is drawn, topmost first (`EnumWindows` order; measured on this
        machine: a menu comes before its window, a later window before an earlier one). Visible and
        not cloaked (a cloaked window, e.g. on another virtual desktop, is not on screen), not
        minimised, with an area. Untitled windows are kept: menus, tooltips and overlays are
        exactly what a picture of another window must be masked against."""
        w = self._w
        out = []
        for hwnd in w.top_level_windows():
            if not w.user32.IsWindowVisible(hwnd) or w.cloaked(hwnd) or w.user32.IsIconic(hwnd):
                continue
            rect = w.rect(hwnd)
            if rect.empty:
                continue
            pid = w.pid(hwnd)
            owner = w.owner_of(hwnd)
            out.append(
                StackEntry(
                    ref=window_ref(hwnd),
                    pid=pid,
                    process_name=self._process_name(pid) if pid else "",
                    class_name=clip(w.class_name(hwnd)),
                    rect=rect,
                    owner=window_ref(owner) if owner else None,
                )
            )
        return out

    def grab(self, rect: Rect) -> bytes:
        import mss

        if rect.empty:
            raise ToolError("nothing to capture: the area is empty")
        with mss.MSS() as sct:
            shot = sct.grab(
                {"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height}
            )
            if (shot.width, shot.height) != (rect.width, rect.height):
                raise ToolError("the screen capture does not have the size that was asked for")
            return bytes(shot.rgb)

    def focus(self, window_ref: str) -> None:
        self._w.bring_to_front(self._top_hwnd(window_ref))

    def foreground(self) -> WindowInfo | None:
        hwnd = self._w.foreground_root()
        if not hwnd:
            return None
        return self._window_info(hwnd, self.monitors(), hwnd)

    def invoke(self, ref: str) -> None:
        control, _ = self._find(ref)
        with self._ui():
            pattern = self._pattern(control, "InvokePattern")
            if pattern is None:
                raise ToolError("element does not support Invoke; use desktop.click")
            pattern.Invoke(waitTime=0)

    def click(self, ref: str, x: int, y: int) -> None:
        """Click the point the tool already checked, after looking at it once more: what is at
        (x, y) must still be the target or inside it. (The few milliseconds between this check
        and the mouse event remain a gap; the approval binds the element's rect.)"""
        hit = self.element_at(x, y)
        if not is_target_or_inside(hit, ref):
            raise ToolError(f"what is at ({x},{y}) changed; not clicking")
        self._w.click_at(x, y)

    def set_value(self, ref: str, text: str) -> None:
        control, _ = self._find(ref)
        with self._ui():
            pattern = self._pattern(control, "ValuePattern")
            if pattern is None:
                raise ToolError("element has no Value pattern; use desktop.type_text")
            if pattern.IsReadOnly:
                raise ToolError("element is read-only")
            if not pattern.SetValue(text, waitTime=0):
                raise ToolError("SetValue failed")

    def read_value(self, ref: str) -> str | None:
        control, _ = self._find(ref)
        with self._ui():
            if control.IsPassword:
                return None
            pattern = self._pattern(control, "ValuePattern")
            if pattern is not None:
                return normalise_newlines(pattern.Value)[:_READ_CAP]
            pattern = self._pattern(control, "TextPattern")
            if pattern is not None:
                return normalise_newlines(pattern.DocumentRange.GetText(_READ_CAP))
        return None

    # -- typing ---------------------------------------------------------------------------

    def _has_focus(self, control: Any, hwnd: int) -> bool:
        """True only if the target's window is in the foreground *and* the target element
        holds keyboard focus (SendKeys goes to whatever has focus, not to the element)."""
        if self._w.foreground_root() != hwnd:
            return False
        with self._ui():
            focused = self._auto.GetFocusedControl()
            return focused is not None and focused.GetRuntimeId() == control.GetRuntimeId()

    def _acquire_focus(self, control: Any, hwnd: int) -> bool:
        for _ in range(20):  # up to ~1 s: focus changes are asynchronous
            if self._w.foreground_root() != hwnd:
                self._w.bring_to_front(hwnd)
            with self._ui():
                control.SetFocus()
            if self._has_focus(control, hwnd):
                return True
            time.sleep(0.05)
        return False

    def type_text(self, ref: str, text: str, ctx: ToolContext) -> int:
        if any(ord(c) > 0xFFFF for c in text):
            raise ToolError("type_text supports only Basic Multilingual Plane characters")
        control, hwnd = self._find(ref)
        typed = 0
        try:
            ctx.check()
            if not self._acquire_focus(control, hwnd):
                raise ToolError(
                    "could not give the target element keyboard focus; nothing was typed",
                    {"typed": 0, "total": len(text)},
                )
            for chunk in chunks(text):
                ctx.check()
                if not self._has_focus(control, hwnd):
                    raise ToolError(
                        f"focus left the target element after {typed} of {len(text)} characters",
                        {"typed": typed, "total": len(text)},
                    )
                with self._ui():
                    self._auto.SendKeys(escape_sendkeys(chunk), interval=0.005, waitTime=0)
                typed += len(chunk)
        except Interrupted as e:
            raise Interrupted(e.reason, {"typed": typed, "total": len(text)}) from None
        return typed
