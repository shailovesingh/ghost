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

import contextlib
import logging
import os
import platform as _platform
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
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


# FOLDERID_* of the shell (knownfolders.h)
_KNOWN_FOLDERS = {
    "downloads": "374de290-123f-4565-9164-39c4925e467b",
    "documents": "fdd39ad0-238f-46af-adb4-6c85480369c7",
    "desktop": "b4bfcc3a-db2c-424c-b029-7fe99a87c641",
}
KNOWN_FOLDER_NAMES = tuple(_KNOWN_FOLDERS)


def known_folder(name: str) -> Path:
    """Where Windows keeps Downloads, Documents or the Desktop now (OneDrive can move them).
    `NotImplementedError` off Windows (Linux: Phase 1c); `OSError` if Windows refuses."""
    if sys.platform != "win32":
        raise NotImplementedError("known folders are looked up on Windows only")
    import ctypes
    import uuid
    from ctypes import POINTER, c_void_p, wintypes

    guid = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(_KNOWN_FOLDERS[name]).bytes_le)
    shell32 = ctypes.WinDLL("shell32")
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    get = shell32.SHGetKnownFolderPath
    get.argtypes = [c_void_p, wintypes.DWORD, wintypes.HANDLE, POINTER(c_void_p)]
    get.restype = ctypes.c_long
    out = c_void_p()
    try:
        # KF_FLAG_DONT_VERIFY: the answer is where the folder belongs, even if it is not there
        result = get(ctypes.byref(guid), 0x4000, None, ctypes.byref(out))
        if result != 0 or not out.value:
            raise OSError(f"Windows did not say where {name} is ({_hresult(result)})")
        return Path(ctypes.wstring_at(out.value))
    finally:
        ole32.CoTaskMemFree(out)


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


def replace_file(new: Path, path: Path) -> None:
    """`os.replace`, patient for about 2 s: Windows refuses while another program has the file
    open (a virus scanner does), and what is being saved may not come again (A237, A318)."""
    for _ in range(40):
        try:
            os.replace(new, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(new, path)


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


# --- the box: a process in a Windows AppContainer (Phase 8b, D57) ---------------------------------
#
# An AppContainer is a token that can touch only what is granted to its own SID, plus what "ALL
# APPLICATION PACKAGES" can read (system files). With no capability it has no network at all, not
# even 127.0.0.1. Only this section calls the Win32 API for it; `ghost/sandbox.py` decides what to
# grant and start, and `ghost/box.py` is what runs inside.

_NO_BOX = "the box (a Windows AppContainer) exists on Windows only"
_ALREADY_EXISTS = 0x800700B7
_FILE_READ_EXECUTE = 0x1200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
_FILE_MODIFY = 0x1301BF  # what `icacls` calls (M): read, write, execute and delete
_INHERIT_ALL = 0x3  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
_ATTR_HANDLE_LIST = 0x00020002
_ATTR_SECURITY_CAPABILITIES = 0x00020009
_ATTR_JOB_LIST = 0x0002000D
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESTDHANDLES = 0x100
_JOB_KILL_ON_CLOSE = 0x2000
_JOB_ACTIVE_PROCESS_LIMIT = 0x8
_JOB_PROCESS_MEMORY = 0x100
_CREATE_SUSPENDED = 0x4
_TOKEN_DEFAULT_DACL = 6  # TOKEN_INFORMATION_CLASS
_JOB_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
_STILL_ACTIVE = 259
_JOB_UI_RESTRICTIONS = 4  # JobObjectBasicUIRestrictions
# Every JOB_OBJECT_UILIMIT_*: handles of other processes, reading and writing the clipboard, system
# and display settings, global atoms, making or switching desktops, shutting Windows down
_JOB_UI_ALL = 0xFF
# DESKTOP_READOBJECTS | DESKTOP_WRITEOBJECTS: the least with which user32 loads in the box
# (measured; the box's Python needs it for `_ctypes`). No right to make windows or hooks on the
# desktop, or to switch the screen to it.
_DESKTOP_BOX_ACCESS = 0x81
_DESKTOP_PREFIX = "ghost-box-"
_DESKTOP_START_S = 30  # a helper that says nothing in this time is ended, and no box starts


def _hresult(hr: int) -> str:
    return f"0x{hr & 0xFFFFFFFF:08X}"


def _box_libs():  # type: ignore[no-untyped-def]
    """kernel32, advapi32 and userenv with the argument types this section needs."""
    import ctypes
    from ctypes import POINTER, c_void_p, wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv")
    size_t_p = POINTER(ctypes.c_size_t)
    k32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        c_void_p,
        c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        c_void_p,
        wintypes.LPCWSTR,
        c_void_p,
        c_void_p,
    ]
    k32.CreateProcessW.restype = wintypes.BOOL
    k32.CreatePipe.argtypes = [
        POINTER(wintypes.HANDLE),
        POINTER(wintypes.HANDLE),
        c_void_p,
        wintypes.DWORD,
    ]
    k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [c_void_p]
    k32.InitializeProcThreadAttributeList.argtypes = [
        c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        size_t_p,
    ]
    k32.UpdateProcThreadAttribute.argtypes = [
        c_void_p,
        wintypes.DWORD,
        c_void_p,
        c_void_p,
        c_void_p,
        c_void_p,
        c_void_p,
    ]
    k32.DeleteProcThreadAttributeList.argtypes = [c_void_p]
    k32.CreateJobObjectW.argtypes = [c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        c_void_p,
        wintypes.DWORD,
    ]
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, POINTER(c_void_p)]
    adv.ConvertSidToStringSidW.argtypes = [c_void_p, POINTER(wintypes.LPWSTR)]
    adv.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        c_void_p,
        c_void_p,
        POINTER(c_void_p),
        c_void_p,
        POINTER(c_void_p),
    ]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.SetEntriesInAclW.argtypes = [wintypes.ULONG, c_void_p, c_void_p, POINTER(c_void_p)]
    adv.SetEntriesInAclW.restype = wintypes.DWORD
    adv.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        c_void_p,
        c_void_p,
        c_void_p,
        c_void_p,
    ]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        c_void_p,
        wintypes.DWORD,
        POINTER(c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wintypes.LPCWSTR,
        POINTER(c_void_p),
    ]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long
    adv.FreeSid.argtypes = [c_void_p]
    return k32, adv, userenv


def _sid_string(adv, k32, sid) -> str:  # type: ignore[no-untyped-def]
    import ctypes
    from ctypes import c_void_p, wintypes

    text = wintypes.LPWSTR()
    if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise OSError(ctypes.get_last_error(), "could not print a SID")
    value = text.value or ""
    k32.LocalFree(ctypes.cast(text, c_void_p))
    return value


def appcontainer_create(name: str) -> str:
    """Create the AppContainer profile `name` with **no capabilities** (no network, nothing), or
    find it if it exists, and return its SID as text. The profile stays until
    `appcontainer_delete`. Raises `OSError`; `NotImplementedError` off Windows."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    from ctypes import c_void_p

    k32, adv, userenv = _box_libs()
    sid = c_void_p()
    hr = userenv.CreateAppContainerProfile(
        name, name, "Ghost's agent box: no capabilities", None, 0, ctypes.byref(sid)
    )
    if hr == ctypes.c_long(_ALREADY_EXISTS).value:
        hr = userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid))
    if hr != 0:
        raise OSError(f"the AppContainer profile {name!r} could not be made: {_hresult(hr)}")
    try:
        return _sid_string(adv, k32, sid)
    finally:
        adv.FreeSid(sid)


def appcontainer_delete(name: str) -> None:
    """Delete the profile (it is not an error if it is already gone)."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    _, _, userenv = _box_libs()
    hr = userenv.DeleteAppContainerProfile(name)
    if hr not in (0, -2147024894):  # S_OK, or "not found" (0x80070002)
        raise OSError(f"the AppContainer profile {name!r} could not be deleted: {_hresult(hr)}")


def derive_capability_sid(name: str) -> str:
    """The SID of the named capability `name` (a fixed function of the name, the same on every
    run), as text. A capability that no program ever declared grants nothing by itself: it is a
    name for a folder grant. `NotImplementedError` off Windows; `OSError` if Windows refuses."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    from ctypes import POINTER, c_void_p, wintypes

    k32, adv, _ = _box_libs()
    base = ctypes.WinDLL("KernelBase", use_last_error=True)  # not exported by kernel32 itself
    base.DeriveCapabilitySidsFromName.argtypes = [
        wintypes.LPCWSTR,
        POINTER(c_void_p),
        POINTER(wintypes.DWORD),
        POINTER(c_void_p),
        POINTER(wintypes.DWORD),
    ]
    base.DeriveCapabilitySidsFromName.restype = wintypes.BOOL
    groups, caps = c_void_p(), c_void_p()
    n_groups, n_caps = wintypes.DWORD(), wintypes.DWORD()
    if not base.DeriveCapabilitySidsFromName(
        name, ctypes.byref(groups), ctypes.byref(n_groups), ctypes.byref(caps), ctypes.byref(n_caps)
    ):
        raise OSError(ctypes.get_last_error(), f"could not derive a capability SID for {name!r}")
    try:
        if n_caps.value < 1:
            raise OSError(0, f"no capability SID was derived for {name!r}")
        return _sid_string(adv, k32, ctypes.cast(caps, POINTER(c_void_p))[0])
    finally:
        for array, count in ((groups, n_groups), (caps, n_caps)):
            if array.value:
                items = ctypes.cast(array, POINTER(c_void_p))
                for i in range(count.value):
                    k32.LocalFree(items[i])
                k32.LocalFree(array)


def grant_appcontainer(path: Path, sid: str, *, write: bool) -> None:
    """Add one inheritable allow entry for `sid` (an AppContainer's, or a capability's) to the
    folder `path`: read and execute, or (`write`) also write and delete. Files and folders made
    inside later inherit it; nothing else on the folder changes. Only ever for folders Ghost made
    itself."""
    _change_entry(path, sid, 1, _FILE_MODIFY if write else _FILE_READ_EXECUTE)  # GRANT_ACCESS


def revoke_appcontainer(path: Path, sid: str) -> None:
    """Remove every explicit entry for `sid` from the folder `path` (what `grant_appcontainer`
    added), and with it the copies inherited by what is inside. Nothing else changes."""
    _change_entry(path, sid, 4, 0)  # REVOKE_ACCESS


def _change_entry(path: Path, sid: str, mode: int, access: int) -> None:
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    from ctypes import Structure, c_void_p, wintypes

    class TRUSTEE(Structure):
        _fields_ = [
            ("pMultipleTrustee", c_void_p),
            ("MultipleTrusteeOperation", ctypes.c_int),
            ("TrusteeForm", ctypes.c_int),
            ("TrusteeType", ctypes.c_int),
            ("ptstrName", c_void_p),
        ]

    class EXPLICIT_ACCESS(Structure):
        _fields_ = [
            ("grfAccessPermissions", wintypes.DWORD),
            ("grfAccessMode", ctypes.c_int),
            ("grfInheritance", wintypes.DWORD),
            ("Trustee", TRUSTEE),
        ]

    k32, adv, _ = _box_libs()
    raw_sid = c_void_p()
    if not adv.ConvertStringSidToSidW(sid, ctypes.byref(raw_sid)):
        raise OSError(ctypes.get_last_error(), f"{sid!r} is not a SID")
    old_acl, descriptor, new_acl = c_void_p(), c_void_p(), c_void_p()
    folder = str(path)
    try:
        # SE_FILE_OBJECT = 1, DACL_SECURITY_INFORMATION = 4
        code = adv.GetNamedSecurityInfoW(
            folder, 1, 4, None, None, ctypes.byref(old_acl), None, ctypes.byref(descriptor)
        )
        if code:
            raise OSError(code, f"could not read the permissions of {folder}")
        # TRUSTEE_IS_SID = 0, TRUSTEE_IS_UNKNOWN = 0; mode: GRANT_ACCESS 1, REVOKE_ACCESS 4
        entry = EXPLICIT_ACCESS(
            access,
            mode,
            _INHERIT_ALL,
            TRUSTEE(None, 0, 0, 0, raw_sid.value),
        )
        code = adv.SetEntriesInAclW(1, ctypes.byref(entry), old_acl, ctypes.byref(new_acl))
        if code:
            raise OSError(code, "could not build the new permission list")
        code = adv.SetNamedSecurityInfoW(folder, 1, 4, None, None, new_acl, None)
        if code:
            raise OSError(code, f"could not change the permissions of {folder}")
    finally:
        for pointer in (new_acl, descriptor, raw_sid):
            if pointer.value:
                k32.LocalFree(pointer)


# --- who may open a box (A279) -------------------------------------------------------------------
#
# By default a process and its threads may be opened by their AppContainer, so two boxes of one
# profile could read and write each other's memory and set each other's threads, whatever their
# capabilities. Each box is therefore given an access list that names the owner and SYSTEM only: an
# AppContainer is let in by a list only if it names the container or one of its capabilities too.


def _current_user_sid(adv, k32) -> str:  # type: ignore[no-untyped-def]
    import ctypes
    from ctypes import POINTER, byref, c_void_p, wintypes

    k32.GetCurrentProcess.restype = wintypes.HANDLE
    token, needed = wintypes.HANDLE(), wintypes.DWORD()
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        c_void_p,
        wintypes.DWORD,
        POINTER(wintypes.DWORD),
    ]
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, byref(token)):  # TOKEN_QUERY
        raise OSError(ctypes.get_last_error(), "could not open this process's token")
    try:
        adv.GetTokenInformation(token, 1, None, 0, byref(needed))  # 1: TokenUser
        buffer = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, 1, buffer, needed, byref(needed)):
            raise OSError(ctypes.get_last_error(), "could not read the user's SID")
        return _sid_string(adv, k32, ctypes.cast(buffer, POINTER(c_void_p))[0])
    finally:
        k32.CloseHandle(token)


def _access_list(adv, k32, *more: str):  # type: ignore[no-untyped-def]
    """A security descriptor whose protected access list names the owner, SYSTEM, the SIDs in
    `more` and nobody else, and that list. Free the descriptor with `LocalFree`."""
    import ctypes
    from ctypes import POINTER, byref, c_void_p, wintypes

    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        POINTER(c_void_p),
        c_void_p,
    ]
    adv.GetSecurityDescriptorDacl.argtypes = [
        c_void_p,
        POINTER(wintypes.BOOL),
        POINTER(c_void_p),
        POINTER(wintypes.BOOL),
    ]
    descriptor, dacl = c_void_p(), c_void_p()
    present, defaulted = wintypes.BOOL(), wintypes.BOOL()
    names = ["SY", _current_user_sid(adv, k32), *more]
    sddl = "D:P" + "".join(f"(A;;GA;;;{name})" for name in names)
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, byref(descriptor), None
    ) or not adv.GetSecurityDescriptorDacl(
        descriptor, byref(present), byref(dacl), byref(defaulted)
    ):
        raise OSError(ctypes.get_last_error(), "the box's access rules could not be made")
    return descriptor, dacl


def _set_default_access(adv, k32, process, dacl) -> None:  # type: ignore[no-untyped-def]
    """What a new thread (or other object) of `process` gets when it names no rules of its own.
    With the owner and SYSTEM only the box cannot use what it makes itself and does not start
    (measured: 0xC0000142), so this list also names the box's own capability, which no other box
    holds."""
    import ctypes
    from ctypes import POINTER, byref, c_void_p, wintypes

    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, POINTER(wintypes.HANDLE)]
    adv.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, c_void_p, wintypes.DWORD]
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(process, 0x80 | 0x8, byref(token)):  # ADJUST_DEFAULT | QUERY
        raise OSError(ctypes.get_last_error(), "could not open the box's token")
    try:
        value = c_void_p(dacl.value)  # TOKEN_DEFAULT_DACL: one pointer
        if not adv.SetTokenInformation(
            token, _TOKEN_DEFAULT_DACL, byref(value), ctypes.sizeof(value)
        ):
            raise OSError(ctypes.get_last_error(), "the box's default access could not be set")
    finally:
        k32.CloseHandle(token)


# --- the box's desktop (A257) --------------------------------------------------------------------
#
# A process on the owner's desktop can copy the screen, open the clipboard and read window titles,
# AppContainer or not. So every box gets a desktop of its own, on the logon session's unnamed window
# station, which is never shown. A desktop on the owner's station ("WinSta0") is NOT enough: the box
# can open "Default" from there and move a thread onto it, and then copy the screen (measured). From
# the other station "WinSta0" cannot be opened with any right. The station is shared with whatever
# else uses it (browser sandboxes do); only the desktop is Ghost's, and its access list names the
# owner and one capability made for this one box.
#
# `CreateDesktopW` makes a desktop on the station the calling *process* is on, and changing that
# in a program with threads would move the others too. So a small helper process makes and holds it.


def _hold_desktop(name: str, box_sid: str, access: int) -> None:
    """Runs in a process of its own (`_start_desktop` passes this function's source to it): make the
    desktop `name` that only the owner and `box_sid` may open, print "station\\desktop", and keep it
    until stdin closes, which also happens when the process that asked for it dies."""
    import ctypes
    import sys
    from ctypes import POINTER, byref, c_void_p, wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("descriptor", c_void_p),
            ("inherit", wintypes.BOOL),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        c_void_p,
        wintypes.DWORD,
        POINTER(wintypes.DWORD),
    ]
    adv.ConvertSidToStringSidW.argtypes = [c_void_p, POINTER(wintypes.LPWSTR)]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        POINTER(c_void_p),
        c_void_p,
    ]
    user32.CreateWindowStationW.restype = wintypes.HANDLE
    user32.CreateWindowStationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        c_void_p,
    ]
    user32.SetProcessWindowStation.argtypes = [wintypes.HANDLE]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        c_void_p,
        c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        c_void_p,
    ]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        c_void_p,
        wintypes.DWORD,
        c_void_p,
    ]

    def check(ok: object) -> None:
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    token, needed, text = wintypes.HANDLE(), wintypes.DWORD(), wintypes.LPWSTR()
    check(adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, byref(token)))  # TOKEN_QUERY
    adv.GetTokenInformation(token, 1, None, 0, byref(needed))  # 1: TokenUser
    buffer = ctypes.create_string_buffer(needed.value)
    check(adv.GetTokenInformation(token, 1, buffer, needed, byref(needed)))
    check(adv.ConvertSidToStringSidW(ctypes.cast(buffer, POINTER(c_void_p))[0], byref(text)))
    owner = text.value

    def security(sddl: str) -> SecurityAttributes:
        descriptor = c_void_p()
        check(
            adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, byref(descriptor), None
            )
        )
        return SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)

    # the unnamed station of this logon session. If it exists already (usually), its own access list
    # stands and this one is ignored; a new one lets app containers in as the system's default does
    station = user32.CreateWindowStationW(
        None, 0, 0x000F037F, byref(security(f"D:(A;;GA;;;{owner})(A;;0x20327;;;AC)"))
    )
    check(station)
    check(user32.SetProcessWindowStation(station))  # this helper only
    desktop = user32.CreateDesktopW(
        name,
        None,
        None,
        0,
        0x10000000,  # GENERIC_ALL, for this handle
        byref(security(f"D:P(A;;GA;;;{owner})(A;;{access:#x};;;{box_sid})")),
    )
    check(desktop)
    station_name = ctypes.create_unicode_buffer(256)
    check(user32.GetUserObjectInformationW(station, 2, station_name, 512, None))  # UOI_NAME
    print(f"{station_name.value}\\{name}", flush=True)
    sys.stdin.buffer.read()


def _start_desktop(box_sid: str):  # type: ignore[no-untyped-def]
    """A desktop of its own for one box, under an unguessable name. Returns (the helper process that
    holds it, "station\\desktop"). Raises `OSError` if it cannot be made."""
    import inspect
    import secrets
    import subprocess
    import threading

    name = _DESKTOP_PREFIX + secrets.token_hex(16)
    code = inspect.getsource(_hold_desktop) + (
        "\nimport sys\n_hold_desktop(sys.argv[1], sys.argv[2], int(sys.argv[3]))\n"
    )
    holder = subprocess.Popen(
        # the real interpreter, not a virtual environment's redirector: one process to end
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-c", code]
        + [name, box_sid, str(_DESKTOP_BOX_ACCESS)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_CREATE_NO_WINDOW,
    )
    hung = threading.Timer(_DESKTOP_START_S, holder.kill)
    hung.start()
    try:
        line = holder.stdout.readline().decode("utf-8", "replace").strip()
        hung.cancel()
        if not line.endswith("\\" + name):
            _, errors = holder.communicate(timeout=10)
            reason = errors.decode("utf-8", "replace").strip().splitlines()
            raise OSError(
                "the box's hidden desktop could not be made: "
                + (reason[-1][:200] if reason else "the helper said nothing")
            )
    except BaseException:
        hung.cancel()
        _release_desktop(holder)
        raise
    return holder, line


def _release_desktop(holder) -> None:  # type: ignore[no-untyped-def]
    """Let the helper go: its handles close, and with the box gone the desktop is destroyed."""
    import subprocess

    with contextlib.suppress(OSError):
        holder.stdin.close()
    try:
        holder.wait(5)
    except subprocess.TimeoutExpired:
        holder.kill()
        holder.wait(5)
    for stream in (holder.stdout, holder.stderr):
        with contextlib.suppress(OSError):
            stream.close()


def box_desktops() -> list[str]:
    """The names of the boxes' desktops that exist now (for the tests: none should be left over)."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    from ctypes import c_void_p, wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowStationW.restype = wintypes.HANDLE
    user32.CreateWindowStationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        c_void_p,
    ]
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPARAM)
    user32.EnumDesktopsW.argtypes = [wintypes.HANDLE, callback, wintypes.LPARAM]
    user32.CloseWindowStation.argtypes = [wintypes.HANDLE]
    station = user32.CreateWindowStationW(None, 0, 0x000F037F, None)  # opens it; no switching
    if not station:
        raise OSError(ctypes.get_last_error(), "could not open the window station")
    names: list[str] = []
    try:
        user32.EnumDesktopsW(station, callback(lambda name, _: names.append(name) or True), 0)
    finally:
        user32.CloseWindowStation(station)
    return [n for n in names if n.startswith(_DESKTOP_PREFIX)]


class BoxProcess:
    """A process started in the box: three pipes (`stdin`, `stdout`, `stderr`, binary; the writer
    is flushed by its user), a desktop of its own (`desktop`, "station\\name") and a Job object that
    kills it when the job handle closes, when the job is terminated, or when this process ends. It
    offers what `subprocess.Popen` offers that `BoxHost` uses, so a plain subprocess can stand in
    for it in tests on any OS."""

    def __init__(  # type: ignore[no-untyped-def]
        self, k32, process, thread, job, pid, stdin, stdout, stderr, holder, desktop: str
    ) -> None:
        self._k32, self._process, self._job = k32, process, job
        self._holder, self.desktop = holder, desktop
        self.pid = pid
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr
        k32.CloseHandle(thread)
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if (
            self.returncode is None
            and self._process is not None
            and self._k32.WaitForSingleObject(self._process, 0) == 0
        ):
            import ctypes
            from ctypes import wintypes

            code = wintypes.DWORD()
            self._k32.GetExitCodeProcess(self._process, ctypes.byref(code))
            self.returncode = code.value
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        import subprocess

        ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if self.returncode is None and self._k32.WaitForSingleObject(self._process, ms) != 0:
            raise subprocess.TimeoutExpired("the box", timeout or 0)
        code = self.poll()
        assert code is not None
        return code

    def kill(self) -> None:
        """End the box and anything in its job, at once. Safe to call twice."""
        if self._job is not None:
            self._k32.TerminateJobObject(self._job, 1)

    terminate = kill

    def close(self) -> None:
        """Kill it if it still runs, and release every handle (the pipes and the desktop)."""
        self.kill()
        if self._process is not None:
            self._k32.WaitForSingleObject(self._process, 5000)  # gone before its desktop goes
        for stream in (self.stdin, self.stdout, self.stderr):
            with contextlib.suppress(OSError):
                stream.close()
        for name in ("_process", "_job"):
            handle = getattr(self, name)
            if handle is not None:
                self._k32.CloseHandle(handle)
                setattr(self, name, None)
        if self._holder is not None:
            _release_desktop(self._holder)
            self._holder = None


def start_in_appcontainer(
    exe: Path,
    args: list[str],
    cwd: Path,
    env: Mapping[str, str],
    sid: str,
    capabilities: Sequence[str] = (),
    memory_limit: int | None = None,
) -> BoxProcess:
    """Start `exe` in the AppContainer `sid` with only the named `capabilities` (SIDs as text:
    here a per-task folder capability, never a network one), in a Job object (kill on
    close; no child process; every user-interface restriction) and on a hidden desktop made for it
    alone, on another window station than the owner's (A257); for that desktop it also gets one
    capability made for this box. Its stdin, stdout and stderr are three new anonymous pipes and the
    only handles it inherits (a handle list says so: nothing else of this process leaks in). The
    environment is exactly `env`. No other process of the container may open it or its threads
    (A279): it is started suspended, its access rules are set, and only then does it run.
    `memory_limit` (bytes) is what it may commit. Raises `OSError`: if the desktop, a restriction
    or an access rule cannot be set, nothing runs."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    import msvcrt
    import secrets
    import subprocess
    from ctypes import Structure, byref, c_void_p, wintypes

    class SECURITY_CAPABILITIES(Structure):
        _fields_ = [
            ("AppContainerSid", c_void_p),
            ("Capabilities", c_void_p),
            ("CapabilityCount", wintypes.DWORD),
            ("Reserved", wintypes.DWORD),
        ]

    class SID_AND_ATTRIBUTES(Structure):
        _fields_ = [("Sid", c_void_p), ("Attributes", wintypes.DWORD)]

    class SECURITY_ATTRIBUTES(Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class STARTUPINFOW(Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class STARTUPINFOEXW(Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", c_void_p)]

    class PROCESS_INFORMATION(Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class BASIC_LIMITS(Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMITS(Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMITS),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k32, adv, _ = _box_libs()
    raw_sid = c_void_p()
    if not adv.ConvertStringSidToSidW(sid, byref(raw_sid)):
        raise OSError(ctypes.get_last_error(), f"{sid!r} is not a SID")
    opened: list[int] = []  # every handle made here: closed on a failure
    attrs = None
    cap_sids: list[c_void_p] = []
    job = None
    holder = None
    process = None
    created = False
    descriptor = own = None
    try:
        # the box's own desktop, and the capability that alone (with the owner) may open it
        desktop_cap = derive_capability_sid(f"ghost-desktop-{secrets.token_hex(16)}")
        holder, desktop = _start_desktop(desktop_cap)
        capabilities = [*capabilities, desktop_cap]
        for text in capabilities:
            cap = c_void_p()
            if not adv.ConvertStringSidToSidW(text, byref(cap)):
                raise OSError(ctypes.get_last_error(), f"{text!r} is not a SID")
            cap_sids.append(cap)
        cap_array = (SID_AND_ATTRIBUTES * max(1, len(cap_sids)))()
        for i, cap in enumerate(cap_sids):
            cap_array[i].Sid, cap_array[i].Attributes = cap.value, 4  # SE_GROUP_ENABLED
        # the Job object: the box dies with it, and it may not start a process of its own
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error(), "CreateJobObject failed")
        opened.append(job)
        limits = EXTENDED_LIMITS()
        limits.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE | _JOB_ACTIVE_PROCESS_LIMIT
        limits.BasicLimitInformation.ActiveProcessLimit = 1
        if memory_limit is not None:
            limits.BasicLimitInformation.LimitFlags |= _JOB_PROCESS_MEMORY
            limits.ProcessMemoryLimit = memory_limit
        if not k32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMITS, byref(limits), ctypes.sizeof(limits)
        ):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
        restrictions = wintypes.DWORD(_JOB_UI_ALL)
        if not k32.SetInformationJobObject(
            job, _JOB_UI_RESTRICTIONS, byref(restrictions), ctypes.sizeof(restrictions)
        ):
            raise OSError(
                ctypes.get_last_error(), "the job's user-interface restrictions could not be set"
            )

        # three pipes; the child's end of each is inheritable, ours is not
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)

        def pipe(child_reads: bool) -> tuple[wintypes.HANDLE, wintypes.HANDLE]:
            read_end, write_end = wintypes.HANDLE(), wintypes.HANDLE()
            if not k32.CreatePipe(byref(read_end), byref(write_end), byref(sa), 1 << 16):
                raise OSError(ctypes.get_last_error(), "CreatePipe failed")
            opened.extend([read_end.value, write_end.value])
            ours, child = (write_end, read_end) if child_reads else (read_end, write_end)
            k32.SetHandleInformation(ours, 1, 0)  # HANDLE_FLAG_INHERIT off
            return ours, child

        ours_in, child_in = pipe(child_reads=True)
        ours_out, child_out = pipe(child_reads=False)
        ours_err, child_err = pipe(child_reads=False)

        # the attribute list: the container, the three handles, the job
        count = 3
        size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, count, 0, byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        if not k32.InitializeProcThreadAttributeList(attrs, count, 0, byref(size)):
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
        security = SECURITY_CAPABILITIES(
            raw_sid.value,
            ctypes.cast(cap_array, c_void_p) if cap_sids else None,
            len(cap_sids),
            0,
        )
        handles = (c_void_p * 3)(child_in.value, child_out.value, child_err.value)
        jobs = (c_void_p * 1)(job)
        for attribute, value in (
            (_ATTR_SECURITY_CAPABILITIES, security),
            (_ATTR_HANDLE_LIST, handles),
            (_ATTR_JOB_LIST, jobs),
        ):
            if not k32.UpdateProcThreadAttribute(
                attrs, 0, attribute, byref(value), ctypes.sizeof(value), None, None
            ):
                raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(si)
        si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput = child_in
        si.StartupInfo.hStdOutput = child_out
        si.StartupInfo.hStdError = child_err
        si.lpAttributeList = ctypes.cast(attrs, c_void_p)
        si.StartupInfo.lpDesktop = desktop
        block = "".join(
            f"{k}={v}\0" for k, v in sorted((env or {}).items(), key=lambda kv: kv[0].upper())
        )
        env_block = ctypes.create_unicode_buffer(block + "\0") if env else None
        pi = PROCESS_INFORMATION()
        descriptor, _ = _access_list(adv, k32)  # A279: the process and its first thread
        own, own_dacl = _access_list(adv, k32, desktop_cap)  # what the box makes itself
        rules = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        ok = k32.CreateProcessW(
            str(exe),
            subprocess.list2cmdline([str(exe), *args]),
            byref(rules),
            byref(rules),
            True,
            _EXTENDED_STARTUPINFO_PRESENT
            | _CREATE_UNICODE_ENVIRONMENT
            | _CREATE_NO_WINDOW
            | _CREATE_SUSPENDED,
            env_block,
            str(cwd),
            byref(si),
            byref(pi),
        )
        if not ok:
            raise OSError(ctypes.get_last_error(), "CreateProcessW in the AppContainer failed")
        created = True
        process = pi.hProcess
        # kept in `opened` until the BoxProcess owns them: a failure below ends the box (its job)
        # and closes everything, so no box runs that nobody owns (A160)
        opened.extend([pi.hProcess, pi.hThread])
        _set_default_access(adv, k32, pi.hProcess, own_dacl)
        k32.ResumeThread.argtypes = [wintypes.HANDLE]
        if k32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
            raise OSError(ctypes.get_last_error(), "the box could not be let run")
        # the child has its ends: ours must not keep them open (or EOF never comes)
        for end in (child_in, child_out, child_err):
            k32.CloseHandle(end)
            opened.remove(end.value)

        def wrap(handle: wintypes.HANDLE, flags: int, mode: str):  # type: ignore[no-untyped-def]
            opened.remove(handle.value)
            return os.fdopen(msvcrt.open_osfhandle(handle.value, flags), mode)

        box = BoxProcess(
            k32,
            pi.hProcess,
            pi.hThread,
            job,
            pi.dwProcessId,
            wrap(ours_in, os.O_WRONLY, "wb"),
            wrap(ours_out, os.O_RDONLY, "rb"),
            wrap(ours_err, os.O_RDONLY, "rb"),
            holder,
            desktop,
        )
        opened.clear()  # the BoxProcess owns the process, the thread's handle was closed by it
        return box
    except BaseException:
        if created and job:
            k32.TerminateJobObject(job, 1)
            k32.WaitForSingleObject(process, 5000)
        for handle in opened:
            k32.CloseHandle(handle)
        if holder is not None:
            _release_desktop(holder)
        raise
    finally:
        if attrs is not None:
            k32.DeleteProcThreadAttributeList(attrs)
        for cap in cap_sids:
            k32.LocalFree(cap)
        k32.LocalFree(raw_sid)
        for rules_made in (descriptor, own):
            if rules_made is not None:
                k32.LocalFree(rules_made)


# --- what a process can see of the owner's desktop (`ghost sandbox-check`, the box tests) -------
#
# Each answers only yes or no. Nothing that was seen is kept, returned, printed or logged.


def _user_libs():  # type: ignore[no-untyped-def]
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BOX)
    import ctypes
    from ctypes import c_void_p, wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetDC.restype = c_void_p
    user32.GetDC.argtypes = [c_void_p]
    user32.ReleaseDC.argtypes = [c_void_p, c_void_p]
    user32.FindWindowExW.restype = c_void_p
    user32.FindWindowExW.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p]
    user32.GetWindowTextLengthW.argtypes = [c_void_p]
    user32.OpenClipboard.argtypes = [c_void_p]
    gdi32.CreateCompatibleDC.restype = c_void_p
    gdi32.CreateCompatibleDC.argtypes = [c_void_p]
    gdi32.CreateCompatibleBitmap.restype = c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = c_void_p
    gdi32.SelectObject.argtypes = [c_void_p, c_void_p]
    gdi32.StretchBlt.argtypes = (
        [c_void_p] + [ctypes.c_int] * 4 + [c_void_p] + [ctypes.c_int] * 4 + [wintypes.DWORD]
    )
    gdi32.GetPixel.restype = wintypes.DWORD
    gdi32.GetPixel.argtypes = [c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.DeleteObject.argtypes = [c_void_p]
    gdi32.DeleteDC.argtypes = [c_void_p]
    return user32, gdi32


def screen_readable() -> bool:
    """Can this process copy a picture of a screen with something on it? (A 64 x 64 shrunken copy,
    only asked whether it has more than one colour, and freed at once.)"""
    user32, gdi32 = _user_libs()
    size = 64
    screen = user32.GetDC(None)
    if not screen:
        return False
    memory = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, size, size)
    try:
        previous = gdi32.SelectObject(memory, bitmap)
        width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        copied = gdi32.StretchBlt(
            memory,
            0,
            0,
            size,
            size,
            screen,
            0,
            0,
            width,
            height,
            0x00CC0020,  # SRCCOPY
        )
        colours = {
            gdi32.GetPixel(memory, x, y) for x in range(0, size, 4) for y in range(0, size, 4)
        }
        gdi32.SelectObject(memory, previous)
        return bool(copied) and len(colours) > 1
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory)
        user32.ReleaseDC(None, screen)


def clipboard_readable() -> bool:
    """Can this process open a clipboard that holds something? It is opened for an instant and only
    the number of formats is asked; no data is read."""
    user32, _ = _user_libs()
    if not user32.OpenClipboard(None):
        return False
    try:
        return user32.CountClipboardFormats() > 0
    finally:
        user32.CloseClipboard()


def window_titles_readable() -> bool:
    """Does this process see any window with a title? Only lengths are asked, never the text."""
    user32, _ = _user_libs()
    window = None
    while window := user32.FindWindowExW(None, window, None, None):
        if user32.GetWindowTextLengthW(window) > 0:
            return True
    return False


# --- secrets at rest (9c): Windows DPAPI ----------------------------------------------------


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32":
        raise NotImplementedError("saving a token needs Windows (Linux: Phase 1c)")
    import ctypes
    from ctypes import byref, c_void_p, wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [c_void_p]
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    call.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p, c_void_p, wintypes.DWORD, c_void_p]
    buffer = ctypes.create_string_buffer(data, len(data))
    source, out = Blob(len(data), ctypes.cast(buffer, c_void_p)), Blob()
    # 1: CRYPTPROTECT_UI_FORBIDDEN. Tied to this Windows account: a copied file is useless
    if not call(byref(source), None, None, None, None, 1, byref(out)):
        raise OSError(ctypes.get_last_error(), "DPAPI refused")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        kernel32.LocalFree(out.data)


def protect_data(data: bytes) -> bytes:
    """Encrypt for this Windows account. Another program running as the same user can decrypt it."""
    return _dpapi(data, protect=True)


def unprotect_data(data: bytes) -> bytes:
    """`OSError` if the data is damaged or was made by another account."""
    return _dpapi(data, protect=False)


# --- the Recycle Bin (9e, D81) -------------------------------------------------------------------
#
# Windows deletes some files for good and reports success (A277: a file larger than the bin, also
# with "recycle" asked for). So a delete has three walls: what Ghost can read beforehand
# (`recycle_refusal`), a helper process on a hidden desktop in which Windows is told to ask before
# it deletes for good (a question there ends the helper and nothing is deleted), and a check in
# that helper that Windows means to use the bin at all. Afterwards the item must be found in the
# bin under its old name. Measured in `docs/plans/phase-9e-spike.md`.

_NO_BIN = "the Recycle Bin is used on Windows only (Linux: Phase 1c)"
RECYCLE_TIMEOUT_S = 20.0
MAX_BIN_PATH = 260  # a longer path cannot go to the bin
_RECYCLE_HELPER = "ghost-bin-"  # the helper's desktop
_DRIVE_FIXED = 3
# offline, recall on open, recall on data access: the content is (partly) only in the cloud
_CLOUD_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000
# FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI | FOF_WANTNUKEWARNING |
# FOFX_RECYCLEONDELETE | FOFX_EARLYFAILURE
_RECYCLE_FLAGS = 0x4 | 0x10 | 0x40 | 0x400 | 0x4000 | 0x80000 | 0x100000
_SHARING = "0x80270027"


class RecycleRefused(Exception):
    """Nothing was deleted. The message says why."""


class DeletedForGood(Exception):
    """The file is gone and is not in the Recycle Bin."""


class BinFacts(BaseModel):
    """What can be read about the bin that a file would go to. Nothing here changes anything."""

    drive_type: int
    has_bin: bool
    used_bytes: int
    max_mb: int | None
    switched_off: bool  # the drive's setting or a policy
    attributes: int


def bin_refusal(facts: BinFacts, path: str, size: int) -> str | None:
    """Why `path` cannot be moved to the Recycle Bin, or None. Pure."""
    if len(path) >= MAX_BIN_PATH:
        return "its path is too long for the Recycle Bin"
    if facts.attributes & _CLOUD_ATTRIBUTES:
        return "the file is only in the cloud: open it first, or delete it yourself"
    if facts.drive_type != _DRIVE_FIXED or not facts.has_bin:
        return "this drive has no Recycle Bin: the file would be deleted for good"
    if facts.switched_off:
        return "the Recycle Bin is switched off here: the file would be deleted for good"
    if facts.max_mb is None:
        return "the size of this drive's Recycle Bin is not known: open its properties once"
    # A278: more than the bin holds may push older items out for good
    if size + facts.used_bytes > facts.max_mb << 20:
        return "the Recycle Bin is too small for this file with what it already holds"
    return None


def _bin_facts(path: str) -> BinFacts:
    import ctypes
    import winreg
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    root = ctypes.create_unicode_buffer(1024)
    if not k32.GetVolumePathNameW(path, root, len(root)):
        raise OSError(ctypes.get_last_error(), f"cannot tell which drive {path!r} is on")

    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("size", ctypes.c_int64), ("items", ctypes.c_int64)]

    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    has_bin = shell32.SHQueryRecycleBinW(root.value, ctypes.byref(info)) == 0

    def value(hive: int, key: str, name: str) -> int | None:
        try:
            with winreg.OpenKey(hive, key) as opened:
                return int(winreg.QueryValueEx(opened, name)[0])
        except (OSError, ValueError, TypeError):
            return None

    explorer = r"Software\Microsoft\Windows\CurrentVersion"
    volume = ctypes.create_unicode_buffer(64)
    max_mb = nuke = None
    if k32.GetVolumeNameForVolumeMountPointW(root.value, volume, len(volume)):
        guid = volume.value[volume.value.find("{") : volume.value.find("}") + 1]
        key = rf"{explorer}\Explorer\BitBucket\Volume\{guid}"
        max_mb = value(winreg.HKEY_CURRENT_USER, key, "MaxCapacity")
        nuke = value(winreg.HKEY_CURRENT_USER, key, "NukeOnDelete")
    policy = any(
        value(hive, rf"{explorer}\Policies\Explorer", "NoRecycleFiles")
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    )
    return BinFacts(
        drive_type=k32.GetDriveTypeW(root.value),
        has_bin=has_bin,
        used_bytes=max(info.size, 0),
        max_mb=max_mb,
        switched_off=bool(nuke) or policy,
        attributes=getattr(os.lstat(path), "st_file_attributes", 0),
    )


def recycle_refusal(path: str, size: int) -> str | None:
    """Why Ghost will not move `path` (a file of `size` bytes) to the Recycle Bin, or None."""
    if sys.platform != "win32":
        return _NO_BIN
    try:
        return bin_refusal(_bin_facts(path), path, size)
    except OSError as e:
        return f"the Recycle Bin could not be checked: {e}"


def bin_record(item: str) -> str | None:
    """The original path of a `$R...` item of the bin, from its `$I` file; None if it cannot be
    read."""
    meta = _bin_meta(item)
    try:
        with open(meta, "rb") as f:
            raw = f.read(1 << 16)
        if int.from_bytes(raw[:8], "little") != 2:  # the format of Windows 10 and later
            return None
        chars = int.from_bytes(raw[24:28], "little")
        return raw[28 : 28 + 2 * chars].decode("utf-16-le").rstrip("\0")
    except (OSError, UnicodeError):
        return None


def _bin_meta(item: str) -> Path:
    path = Path(item)
    return path.with_name("$I" + path.name[2:])


def _is_bin_item(item: str) -> bool:
    path = Path(item)
    return path.name.startswith("$R") and any(p.lower() == "$recycle.bin" for p in path.parts)


def recycle(path: str, timeout: float = RECYCLE_TIMEOUT_S) -> str:
    """Move the file `path` to the Recycle Bin and return where it is there. `RecycleRefused`:
    nothing was deleted. `DeletedForGood`: it is gone and not in the bin (not seen in any test;
    said rather than hidden). Call `recycle_refusal` first: this repeats none of it."""
    if sys.platform != "win32":
        raise RecycleRefused(_NO_BIN)
    answer = _run_recycle_helper(path, timeout)
    there = os.path.lexists(path)
    item = answer.get("item") if answer else None
    if isinstance(item, str) and _is_bin_item(item) and os.path.lexists(item):
        original = bin_record(item)
        if not there and original is not None and original.lower() == path.lower():
            return item
    if there:
        if answer is None:
            raise RecycleRefused(
                "Windows asked a question instead of using the Recycle Bin, so nothing was deleted"
            )
        if answer.get("hr") == _SHARING:
            raise RecycleRefused("another program has the file open")
        if answer.get("no_bin"):
            raise RecycleRefused("Windows would have deleted it for good, so nothing was deleted")
        raise RecycleRefused(f"Windows did not move it ({answer.get('hr')})")
    raise DeletedForGood(
        "the file is gone, but it was not found in the Recycle Bin: it may be deleted for good"
    )


def restore_from_bin(item: str, path: str) -> None:
    """Move the bin's `item` back to `path`, only if its record names `path`. Never overwrites.
    `OSError` if it is no longer there, is not that file, or something is in the way."""
    if sys.platform != "win32":
        raise NotImplementedError(_NO_BIN)
    original = bin_record(item) if _is_bin_item(item) else None
    if original is None or original.lower() != path.lower() or not os.path.lexists(item):
        raise OSError("it is no longer in the Recycle Bin")
    os.rename(item, path)  # Windows: fails if something is there
    with contextlib.suppress(OSError):
        os.unlink(_bin_meta(item))


def _run_recycle_helper(path: str, timeout: float) -> dict | None:
    """Run `_recycle_child` on a desktop that is never shown, in a job that ends it. Returns its
    answer, or None if it gave none in time (it was showing a question)."""
    import ctypes
    import inspect
    import json
    import msvcrt
    import secrets
    import subprocess
    import threading
    from ctypes import byref, c_void_p, wintypes

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("numbers", wintypes.DWORD * 7),  # position, size, console cells, fill
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    k32, _, _ = _box_libs()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        c_void_p,
        c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        c_void_p,
    ]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    name = _RECYCLE_HELPER + secrets.token_hex(8)
    desktop = user32.CreateDesktopW(name, None, None, 0, 0x10000000, None)  # never switched to
    if not desktop:
        raise RecycleRefused("the delete could not be prepared (no desktop for the helper)")
    job = process = thread = None
    read_end, write_end = os.pipe()
    chunks: list[bytes] = []
    reader = None
    try:
        job = k32.CreateJobObjectW(None, None)
        limits = (ctypes.c_uint64 * 18)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, zeroed
        ctypes.c_uint32.from_buffer(limits, 16).value = _JOB_KILL_ON_CLOSE  # LimitFlags
        if not job or not k32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMITS, byref(limits), ctypes.sizeof(limits)
        ):
            raise RecycleRefused("the delete could not be prepared (no job for the helper)")
        os.set_inheritable(write_end, True)
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = f"WinSta0\\{name}"
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdOutput = msvcrt.get_osfhandle(write_end)
        pi = PROCESS_INFORMATION()
        # the path is one argument, quoted by the standard rules (a Windows name has no quote)
        code = inspect.getsource(_recycle_child) + (
            "\nimport sys\n_recycle_child(sys.argv[1], int(sys.argv[2]))\n"
        )
        # the real interpreter, not a virtual environment's launcher: one process, our handle
        python = getattr(sys, "_base_executable", sys.executable)
        line = subprocess.list2cmdline([python, "-I", "-S", "-c", code, path, str(_RECYCLE_FLAGS)])
        ok = k32.CreateProcessW(
            python,
            ctypes.create_unicode_buffer(line),
            None,
            None,
            True,
            _CREATE_NO_WINDOW | _CREATE_SUSPENDED,
            None,
            None,
            byref(si),
            byref(pi),
        )
        if not ok:
            raise RecycleRefused("the delete helper could not be started")
        process, thread = pi.hProcess, pi.hThread
        if not k32.AssignProcessToJobObject(job, process):
            k32.TerminateProcess(process, 1)  # not in the job, so ending the job misses it (A286)
            raise RecycleRefused("the delete helper could not be limited")
        os.close(write_end)
        write_end = -1

        def collect() -> None:
            while chunk := os.read(read_end, 65536):
                chunks.append(chunk)

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        k32.ResumeThread(thread)
        finished = k32.WaitForSingleObject(process, int(timeout * 1000)) == 0
    finally:
        if job:
            k32.TerminateJobObject(job, 1)  # whatever is left of it
        if process:
            k32.WaitForSingleObject(process, 5000)
        if write_end >= 0:
            os.close(write_end)
        if reader is not None:
            reader.join(5)
        os.close(read_end)
        for handle in (thread, process, job):
            if handle:
                k32.CloseHandle(handle)
        user32.CloseDesktop(desktop)
    if not finished:
        return None
    try:
        answer = json.loads(b"".join(chunks))
    except ValueError:
        answer = None
    return answer if isinstance(answer, dict) else {"hr": "no answer"}


def _recycle_child(path: str, flags_to_use: int) -> None:
    """Runs in a process of its own (`_run_recycle_helper` passes this function's source to it, so
    it uses nothing of this module): move `path` to the bin with `IFileOperation` and print what
    happened as one JSON line. The progress sink refuses a delete that Windows does not mean to
    put in the bin (no `TSF_DELETE_RECYCLE_IF_POSSIBLE`, 0x80)."""
    import ctypes
    import json
    from ctypes import POINTER, byref, c_void_p, wintypes

    ole32 = ctypes.OleDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")

    class GUID(ctypes.Structure):
        _fields_ = [("raw", ctypes.c_ubyte * 16)]

    def guid(text: str) -> GUID:
        value = GUID()
        ole32.CLSIDFromString(text, byref(value))
        return value

    def method(obj, index, *argtypes):  # type: ignore[no-untyped-def]
        table = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
        call = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, *argtypes)(table[index])
        return lambda *args: call(obj, *args)

    seen: dict[str, object] = {"item": None, "no_bin": False, "hr": None}

    def pre_delete(_this, flags, _item):  # type: ignore[no-untyped-def]
        if flags & 0x80:
            return 0
        seen["no_bin"] = True
        return -2147467260  # E_ABORT

    def post_delete(_this, _flags, _item, _hr, new):  # type: ignore[no-untyped-def]
        if new:
            text = c_void_p()
            name = method(c_void_p(new), 5, ctypes.c_uint, POINTER(c_void_p))
            if name(0x80058000, byref(text)) == 0:  # SIGDN_FILESYSPATH
                seen["item"] = ctypes.wstring_at(text)
                ctypes.windll.ole32.CoTaskMemFree(text)
        return 0

    def query(this, _iid, out):  # type: ignore[no-untyped-def]
        out[0] = this
        return 0

    # IFileOperationProgressSink: IUnknown, then 16 methods; 11 and 12 are about deleting
    v, u, s, h = c_void_p, ctypes.c_uint, wintypes.LPCWSTR, ctypes.c_long
    shapes = [
        ([v, POINTER(c_void_p)], query),
        ([], lambda *_: 1),
        ([], lambda *_: 1),
        ([], None),
        ([h], None),
        ([u, v, s], None),
        ([u, v, s, h, v], None),
        ([u, v, v, s], None),
        ([u, v, v, s, h, v], None),
        ([u, v, v, s], None),
        ([u, v, v, s, h, v], None),
        ([u, v], pre_delete),
        ([u, v, h, v], post_delete),
        ([u, v, s], None),
        ([u, v, s, s, u, h, v], None),
        ([u, u], None),
        ([], None),
        ([], None),
        ([], None),
    ]
    functions = [ctypes.WINFUNCTYPE(h, v, *args)(fn or (lambda *_: 0)) for args, fn in shapes]
    table = (v * len(functions))(*[ctypes.cast(f, v).value for f in functions])
    sink = c_void_p(ctypes.addressof(table))
    try:
        ole32.CoInitializeEx(None, 2)  # apartment threaded
        operation, item = c_void_p(), c_void_p()
        ole32.CoCreateInstance(
            byref(guid("{3ad05575-8857-4850-9277-11b85bdb8e09}")),  # FileOperation
            None,
            1,
            byref(guid("{947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8}")),
            byref(operation),
        )
        shell32.SHCreateItemFromParsingName.argtypes = [s, v, v, POINTER(c_void_p)]
        shell32.SHCreateItemFromParsingName.restype = h
        hr = shell32.SHCreateItemFromParsingName(
            path, None, byref(guid("{43826d1e-e718-42ee-bc55-a1e261c37bfe}")), byref(item)
        )
        if hr == 0:
            method(operation, 5, wintypes.DWORD)(flags_to_use)  # SetOperationFlags
            hr = method(operation, 18, v, v)(item, byref(sink))  # DeleteItem
            if hr == 0:
                hr = method(operation, 21)()  # PerformOperations
        seen["hr"] = f"0x{hr & 0xFFFFFFFF:08X}"
    except OSError as e:
        seen["hr"] = f"0x{(e.winerror or 0) & 0xFFFFFFFF:08X}"
    print(json.dumps(seen), flush=True)
