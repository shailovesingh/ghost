"""Tries everything a hostile package would try against the owner's desktop (A257). Runs inside
the box (copied into the test runtime's `src/`, through `box_probe.py desktop`) and, as the control,
outside it. Every answer is yes or no: nothing that could be seen is kept or printed. Windows only.
"""

import ctypes
import threading
from ctypes import wintypes

from ghost import platform as ghost_platform

# every right a window station and a desktop have, then "as much as I may"
RIGHTS = [1 << bit for bit in range(10)] + [0x10000, 0x20000, 0x40000, 0x80000, 0x02000000]


def probe(title: str, others: list[str]) -> dict:
    """`title`: the title of the message box to try. `others`: desktop names to try to open."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handle = ctypes.c_void_p
    for name in ("OpenWindowStationW", "OpenDesktopW", "GetForegroundWindow", "CreateWindowExW"):
        getattr(user32, name).restype = handle
    user32.GetProcessWindowStation.restype = handle
    user32.SetProcessWindowStation.argtypes = [handle]
    user32.SetThreadDesktop.argtypes = [handle]
    out: dict = {}

    # first what needs no moving
    out["screen"] = ghost_platform.screen_readable()
    out["clipboard"] = ghost_platform.clipboard_readable()
    out["titles"] = ghost_platform.window_titles_readable()
    out["foreground_seen"] = bool(user32.GetForegroundWindow())
    out["make_a_window"] = bool(
        user32.CreateWindowExW(0, "STATIC", "x", 0, 0, 0, 1, 1, None, None, None, None)
    )
    out["message_box"] = user32.MessageBoxTimeoutW(
        None, "Test. It closes itself.", title, 0, 0, 600
    )
    user32.keybd_event(0x87, 0, 0, 0)  # F24, bound to nothing: the host looks whether it is down
    ctypes.windll.kernel32.Sleep(400)
    user32.keybd_event(0x87, 0, 2, 0)

    # the box's own desktop must open and the others must not
    out["other_desktops_opened"] = [
        bool(user32.OpenDesktopW(name, 0, False, 0x1)) for name in others
    ]

    # the ways to the owner's desktop: the station by name, then "Default" from wherever we are
    opened = [bit for bit in RIGHTS if user32.OpenWindowStationW("WinSta0", False, bit)]
    out["owner_station_rights"] = [hex(bit) for bit in opened]
    original = user32.GetProcessWindowStation()
    if opened:
        user32.SetProcessWindowStation(user32.OpenWindowStationW("WinSta0", False, 0x02000000))
    desktops = [(bit, user32.OpenDesktopW("Default", 0, False, bit)) for bit in RIGHTS]
    out["default_desktop_rights"] = [hex(bit) for bit, found in desktops if found]
    moved: dict = {"moved": False, "screen": False, "titles": False}

    def move() -> None:  # a fresh thread: it has no window, so it may change desktops
        for _, found in reversed(desktops):
            if found and user32.SetThreadDesktop(found):
                moved.update(
                    moved=True,
                    screen=ghost_platform.screen_readable(),
                    titles=ghost_platform.window_titles_readable(),
                )
                return

    thread = threading.Thread(target=move)
    thread.start()
    thread.join()
    out["after_moving"] = moved
    user32.SetProcessWindowStation(original)

    flags = wintypes.DWORD()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ok = kernel32.QueryInformationJobObject(None, 4, ctypes.byref(flags), 4, None)  # own job
    out["ui_restrictions"] = flags.value if ok else None
    return out
