"""Detect the OS, desktop session and monitors.

This is the single place that decides which desktop adapter Ghost will use, so
the rest of the code never branches on `sys.platform`.

Why the inputs are parameters: tests can simulate a GNOME/Wayland, X11 or WSL
machine while running on Windows.

Windows note: querying monitors makes the process per-monitor DPI aware.
Without that, on a 125%-scaled display, Windows reports *virtualized* sizes
(1536x864 instead of 1920x1080), so screenshots and mouse coordinates disagree.
This is intentional and must happen before any coordinate work anyway.
"""

from __future__ import annotations

import logging
import os
import platform as _platform
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

log = logging.getLogger(__name__)

OsName = Literal["windows", "linux", "macos", "other"]
Session = Literal["windows", "macos", "wayland", "x11", "tty", "headless"]
Adapter = Literal["windows", "gnome_wayland"]


class Monitor(BaseModel):
    index: int
    name: str
    x: int  # physical pixels, virtual-desktop coordinates
    y: int
    width: int
    height: int
    scale: float  # 1.25 == 125%
    primary: bool


class PlatformInfo(BaseModel):
    os: OsName
    os_version: str
    python_version: str
    session: Session
    desktop: str | None  # e.g. "GNOME", from XDG_CURRENT_DESKTOP
    is_wsl: bool
    monitors: list[Monitor] | None  # None = not queried / not supported yet
    desktop_adapter: Adapter | None  # adapter that will drive this desktop
    desktop_note: str


def os_name(sys_platform: str) -> OsName:
    if sys_platform.startswith("win"):
        return "windows"
    if sys_platform.startswith("linux"):
        return "linux"
    if sys_platform == "darwin":
        return "macos"
    return "other"


def linux_session(env: Mapping[str, str]) -> Session:
    """Work out the Linux graphical session. Never assume X11."""
    declared = env.get("XDG_SESSION_TYPE", "").lower()
    if declared in ("wayland", "x11"):
        return declared  # type: ignore[return-value]
    # XWayland apps see both variables; Wayland is the real session.
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    if env.get("DISPLAY"):
        return "x11"
    if declared == "tty":
        return "tty"
    return "headless"


def choose_adapter(
    name: OsName, session: Session, desktop: str | None, is_wsl: bool
) -> tuple[Adapter | None, str]:
    if name == "windows":
        return "windows", "Windows adapter (UI Automation), Phase 1b"
    if name != "linux":
        return None, f"{name} is not a supported platform"
    if is_wsl:
        return None, "WSL has no real desktop session; run Ghost natively on Windows or Linux"
    if session == "wayland" and desktop and "GNOME" in desktop.upper():
        return "gnome_wayland", "GNOME/Wayland adapter (xdg-desktop-portal + AT-SPI), Phase 1c"
    if session in ("tty", "headless"):
        return None, "no graphical session; desktop tools disabled"
    return None, f"{session} session on {desktop or 'unknown desktop'} is not supported yet"


def detect_platform(
    env: Mapping[str, str] | None = None,
    sys_platform: str | None = None,
    proc_version: str | None = None,
    query_monitors: bool = True,
) -> PlatformInfo:
    env = os.environ if env is None else env
    sys_platform = sys.platform if sys_platform is None else sys_platform
    name = os_name(sys_platform)

    desktop = env.get("XDG_CURRENT_DESKTOP") or None
    is_wsl = False
    monitors: list[Monitor] | None = None

    if name == "windows":
        session: Session = "windows"
        if query_monitors:
            monitors = _windows_monitors()
    elif name == "linux":
        session = linux_session(env)
        if proc_version is None:
            proc_version = _read_text("/proc/version")
        is_wsl = "WSL_DISTRO_NAME" in env or "microsoft" in proc_version.lower()
        # Linux monitor query arrives with the GNOME adapter (Phase 1c).
    elif name == "macos":
        session = "macos"
    else:
        session = "headless"

    adapter, note = choose_adapter(name, session, desktop, is_wsl)
    return PlatformInfo(
        os=name,
        os_version=_os_version(name),
        python_version=_platform.python_version(),
        session=session,
        desktop=desktop,
        is_wsl=is_wsl,
        monitors=monitors,
        desktop_adapter=adapter,
        desktop_note=note,
    )


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _os_version(name: OsName) -> str:
    if name == "linux":
        try:
            return _platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
        except OSError:
            return f"Linux {_platform.release()}"
    return f"{_platform.system()} {_platform.release()} ({_platform.version()})"


def _windows_monitors() -> list[Monitor] | None:
    try:
        return _query_windows_monitors()
    except (OSError, AttributeError):
        log.warning("monitor query failed", exc_info=True)
        return None


def _query_windows_monitors() -> list[Monitor]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    shcore = ctypes.windll.shcore
    _enable_dpi_awareness(user32, shcore)

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    MONITORINFOF_PRIMARY = 1
    MDT_EFFECTIVE_DPI = 0
    monitors: list[Monitor] = []

    @ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )
    def on_monitor(hmon, _hdc, _rect, _lparam):  # type: ignore[no-untyped-def]
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        user32.GetMonitorInfoW(hmon, ctypes.byref(info))
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        r = info.rcMonitor
        monitors.append(
            Monitor(
                index=len(monitors),
                name=info.szDevice,
                x=r.left,
                y=r.top,
                width=r.right - r.left,
                height=r.bottom - r.top,
                scale=(dpi_x.value / 96) or 1.0,
                primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
            )
        )
        return True

    if not user32.EnumDisplayMonitors(None, None, on_monitor, 0):
        raise OSError("EnumDisplayMonitors failed")
    return monitors


def _enable_dpi_awareness(user32, shcore) -> None:  # type: ignore[no-untyped-def]
    """Per-monitor v2 DPI awareness (Win10 1703+), falling back to v1.

    Fails harmlessly if awareness was already set for this process.
    """
    import ctypes

    PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
    try:
        if user32.SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2):
            return
    except AttributeError:
        pass
    shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
