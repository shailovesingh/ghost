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
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Literal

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


def ensure_dpi_awareness() -> None:
    """Make this process per-monitor DPI aware. Windows only; a no-op elsewhere. Idempotent.

    Must run before any screenshot, coordinate or UI Automation work (see the module note).
    """
    if sys.platform != "win32":
        return
    import ctypes

    _enable_dpi_awareness(ctypes.windll.user32, ctypes.windll.shcore)


def dpi_awareness() -> str:
    """`per-monitor`, `system`, `unaware`, `unknown` (Windows) or `not-applicable`."""
    if sys.platform != "win32":
        return "not-applicable"
    import ctypes

    user32 = ctypes.windll.user32
    try:
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        context = user32.GetThreadDpiAwarenessContext()
        level = user32.GetAwarenessFromDpiAwarenessContext(context)
    except AttributeError:  # Windows older than 10 1607
        return "unknown"
    return {0: "unaware", 1: "system", 2: "per-monitor"}.get(level, "unknown")


def stdin_is_console() -> bool:
    """True only if stdin is a real interactive console.

    `isatty()` is not enough on Windows: the `NUL` device reports as a TTY there. A console
    handle is the only thing `GetConsoleMode` accepts, so NUL, pipes and files all fail it.
    """
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if not handle:
            return False
        return bool(kernel32.GetConsoleMode(handle, ctypes.byref(wintypes.DWORD())))
    return sys.stdin is not None and sys.stdin.isatty()


def flush_console_input() -> None:
    """Discard everything typed into the console but not yet read. Raises `OSError` on failure.

    A no-op when stdin is not a real console (there is no type-ahead to discard then).
    """
    if not stdin_is_console():
        return
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.FlushConsoleInputBuffer.argtypes = [ctypes.c_void_p]
        if not kernel32.FlushConsoleInputBuffer(kernel32.GetStdHandle(-10)):
            raise OSError("FlushConsoleInputBuffer failed")
        return
    import termios

    try:
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except termios.error as e:
        raise OSError(str(e)) from e


def try_lock_file(path: Path) -> IO[bytes] | None:
    """Take an exclusive lock on `path` (created if missing) without waiting. Returns the open
    file, which holds the lock until it is closed or the process ends (even if it is killed), or
    None if another handle already holds it. Ghost uses it for "one process per task"."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")  # noqa: SIM115 - the caller closes it: it is the lock
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


# --- where an open file really is (R5: a path swapped between the check and the use) -------------

_NOT_YET = "asking where an open file is comes to Linux with Phase 1c (/proc/self/fd)"


def _plain_path(path: str) -> str:
    """The extended-length form (`\\\\?\\C:\\x`, `\\\\?\\UNC\\host\\share`) as an ordinary path."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path[4:] if path.startswith("\\\\?\\") else path


def _kernel32():  # type: ignore[no-untyped-def]
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


def _final_path_of(k32, handle: int) -> str:  # type: ignore[no-untyped-def]
    import ctypes

    size = 1024
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        # flags 0: the DOS drive-letter form, normalised (symlinks and junctions already followed)
        length = k32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if length == 0:
            raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")
        if length < size:
            return _plain_path(buffer.value)
        size = length + 1


def final_path(fd: int) -> str:
    """Where the file behind an open C file descriptor really is, as the OS reports it for the
    handle (links and junctions followed). Windows: `GetFinalPathNameByHandleW`. Raises
    `NotImplementedError` on Linux until Phase 1c, and `OSError` if the OS cannot say."""
    if sys.platform != "win32":
        raise NotImplementedError(_NOT_YET)
    import msvcrt

    return _final_path_of(_kernel32(), msvcrt.get_osfhandle(fd))


class WatchedPath:
    """A handle on a file or folder opened with no access rights and every sharing right, so it
    blocks nobody (a rename of the item itself works while it is open). `where()` says where the
    item is *now*: after a rename it is the new name. Close it (or use it as a context manager)."""

    def __init__(self, path: str) -> None:
        import ctypes

        self._k32 = _kernel32()
        # access 0; share read, write and delete; open existing; backup semantics (a folder too).
        # No "open the link itself" flag: a link is followed, as `os.path.realpath` does.
        handle = self._k32.CreateFileW(path, 0, 0x7, None, 3, 0x02000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), f"could not open {path!r}")
        self._handle: int | None = handle

    def where(self) -> str:
        if self._handle is None:
            raise ValueError("the handle is closed")
        return _final_path_of(self._k32, self._handle)

    def close(self) -> None:
        if self._handle is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> WatchedPath:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def watch_path(path: str) -> WatchedPath:
    """Open `path` (file or folder) for `WatchedPath.where()`. Raises `NotImplementedError` on
    Linux until Phase 1c, and `OSError` if the item cannot be opened."""
    if sys.platform != "win32":
        raise NotImplementedError(_NOT_YET)
    return WatchedPath(path)


STOP_KEY = "Ctrl+Alt+End"
_HOTKEY_ID = 0x6768  # "gh": only this process's thread queue sees it
_WM_HOTKEY, _WM_QUIT, _WM_USER, _PM_NOREMOVE = 0x0312, 0x0012, 0x0400, 0
_MOD_ALT, _MOD_CONTROL, _MOD_NOREPEAT, _VK_END = 0x1, 0x2, 0x4000, 0x23
_ERROR_HOTKEY_ALREADY_REGISTERED = 1409


class StopHotkey:
    """The Stop key (Ctrl+Alt+End), registered with Windows while a task runs. Ghost is told
    when exactly this combination is pressed, anywhere, and sees no other key. `active` is False
    (and `note` says why) if it could not be registered: another program has it, or this is not
    Windows. Use as a context manager, or call `close()`."""

    def __init__(self) -> None:
        self.active = False
        self.note = ""
        self.thread_id = 0
        self._thread: threading.Thread | None = None

    def __enter__(self) -> StopHotkey:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Unregister the key (idempotent). Always called when the task ends."""
        thread, self._thread = self._thread, None
        if thread is None:
            return
        import ctypes

        # A thread id belongs to this thread only while it lives: Windows gives it to another
        # thread, maybe in another program, afterwards, and WM_QUIT would end that program (A84).
        # (A thread whose registration failed has already ended.)
        if thread.is_alive():
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, _WM_QUIT, 0, 0)
        thread.join(2)
        self.active = False


def register_stop_hotkey(on_press: Callable[[], None]) -> StopHotkey:
    """Call `on_press` (on another thread) whenever Ctrl+Alt+End is pressed, until `close()`.
    The registration is made on a thread of its own, which owns the message loop Windows needs."""
    hotkey = StopHotkey()
    if sys.platform != "win32":
        hotkey.note = f"the {STOP_KEY} Stop key exists only on Windows for now"
        return hotkey
    ready = threading.Event()

    def listen() -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32")
        hotkey.thread_id = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        # touch the queue so that it exists before anyone posts to this thread
        user32.PeekMessageW(ctypes.byref(msg), None, _WM_USER, _WM_USER, _PM_NOREMOVE)
        ok = user32.RegisterHotKey(
            None, _HOTKEY_ID, _MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, _VK_END
        )
        if not ok:
            error = ctypes.get_last_error()
            taken = error == _ERROR_HOTKEY_ALREADY_REGISTERED
            hotkey.note = (
                f"{STOP_KEY} is already used by another program"
                if taken
                else f"{STOP_KEY} could not be registered (Windows error {error})"
            )
            ready.set()
            return
        hotkey.active = True
        ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                    try:
                        on_press()
                    except Exception:
                        log.exception("the Stop key handler failed")
        finally:
            user32.UnregisterHotKey(None, _HOTKEY_ID)

    thread = threading.Thread(target=listen, daemon=True, name="ghost-stop-key")
    hotkey._thread = thread
    thread.start()
    if not ready.wait(5):
        hotkey.note = f"{STOP_KEY} could not be registered in time"
    return hotkey


def process_chain(pid: int | None = None) -> frozenset[int]:
    """`pid` (default: this process) and all its ancestors, best effort.

    The desktop policy refuses input to any window owned by one of these processes, so Ghost
    can never type into the terminal that is running it. A reused parent pid only adds a
    process to the set, which is the safe direction.
    """
    pid = os.getpid() if pid is None else pid
    chain = {pid}
    try:
        if sys.platform == "win32":
            lookup = _windows_parent_map().get
        else:
            lookup = _linux_parent
    except OSError:
        log.warning("could not read the process tree", exc_info=True)
        return frozenset(chain | {os.getppid()})
    current = pid
    for _ in range(64):  # a bound, in case of a pid-reuse cycle
        parent = lookup(current)
        if not parent or parent in chain:
            break
        chain.add(parent)
        current = parent
    return frozenset(chain)


def _linux_parent(pid: int) -> int | None:
    stat = _read_text(f"/proc/{pid}/stat")
    # "<pid> (<comm>) <state> <ppid> ...": comm may contain spaces and parentheses.
    fields = stat.rpartition(")")[2].split()
    return int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None


def _windows_parent_map() -> dict[int, int]:
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise OSError("CreateToolhelp32Snapshot failed")
    parents: dict[int, int] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return parents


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
