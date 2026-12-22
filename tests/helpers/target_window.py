"""A Ghost-owned window for the opt-in desktop tests (Windows only, stdlib ctypes).

    python target_window.py <title> [x y [owner_hwnd]] [--menu]

It shows a multi-line EDIT box (control id 100), a BUTTON "Press me" (control id 101) that
appends " [pressed]" to the window title, and a password EDIT (control id 102). With an
`owner_hwnd` (a window of another process) the window is created as an *owned* popup, which UI
Automation lists inside its owner's tree. It prints
`READY <pid> <hwnd>` once visible, and closes itself after three minutes in case a test run is
interrupted. With `--menu` it opens a real pop-up menu (an untitled top-level window of this
process) a moment later, over the edit box, and prints `MENU` just before it does. The desktop
tests start it as a subprocess and kill it by pid; they never touch any other window.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32")

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE, WS_CHILD, WS_BORDER, WS_TABSTOP = 0x10000000, 0x40000000, 0x00800000, 0x00010000
ES_MULTILINE, ES_AUTOVSCROLL, ES_PASSWORD = 0x0004, 0x0040, 0x0020
WS_EX_TOPMOST = 0x00000008
WM_DESTROY, WM_COMMAND, WM_TIMER = 0x0002, 0x0111, 0x0113
EDIT_ID, BUTTON_ID, PASSWORD_ID, LIFETIME_MS = 100, 101, 102, 180_000
MENU_TIMER_ID, MENU_DELAY_MS = 2, 400


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


def _declare() -> None:
    H, U = wintypes.HWND, wintypes.UINT
    user32.DefWindowProcW.argtypes = [H, U, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        H,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = H
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), H, U, U]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.SetWindowTextW.argtypes = [H, wintypes.LPCWSTR]
    user32.GetWindowTextW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
    user32.SetTimer.argtypes = [H, ctypes.c_size_t, U, wintypes.LPVOID]
    user32.DestroyWindow.argtypes = [H]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.ShowWindow.argtypes = [H, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [H]
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, wintypes.LPVOID
    ]  # fmt: skip
    user32.KillTimer.argtypes = [H, ctypes.c_size_t]
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HANDLE
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE


def main() -> int:
    argv = [a for a in sys.argv if a != "--menu"]
    with_menu = len(argv) != len(sys.argv)
    title = argv[1] if len(argv) > 1 else "Ghost target window"
    x, y = (int(argv[2]), int(argv[3])) if len(argv) > 3 else (300, 200)
    owner = int(argv[4]) if len(argv) > 4 else None
    _declare()
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2, like real apps
    base_title = [title]

    @WNDPROC
    def wndproc(hwnd, msg, wparam, lparam):  # noqa: ANN001
        if msg == WM_COMMAND and (wparam & 0xFFFF) == BUTTON_ID:
            user32.SetWindowTextW(hwnd, base_title[0] + " [pressed]")
            return 0
        if msg == WM_TIMER and wparam == MENU_TIMER_ID:
            user32.KillTimer(hwnd, MENU_TIMER_ID)
            menu = user32.CreatePopupMenu()
            for i, label in enumerate(("Menu item one", "Menu item two", "Menu item three")):
                user32.AppendMenuW(menu, 0, i + 1, label)
            print("MENU", flush=True)
            user32.TrackPopupMenu(menu, 0, x + 40, y + 60, 0, hwnd, None)  # until dismissed
            return 0
        if msg == WM_TIMER:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    hinst = kernel32.GetModuleHandleW(None)
    cls = WNDCLASSW()
    cls.lpfnWndProc = wndproc
    cls.hInstance = hinst
    cls.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))  # IDC_ARROW
    cls.hbrBackground = ctypes.c_void_p(6)  # COLOR_WINDOW + 1
    cls.lpszClassName = "GhostTargetWindow"
    if not user32.RegisterClassW(ctypes.byref(cls)):
        raise ctypes.WinError(ctypes.get_last_error())

    hwnd = user32.CreateWindowExW(
        WS_EX_TOPMOST,
        cls.lpszClassName,
        title,
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        x,
        y,
        420,
        260,
        owner,
        None,
        hinst,
        None,
    )
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())
    edit_style = WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL
    user32.CreateWindowExW(0, "EDIT", "", edit_style, 10, 10, 380, 120, hwnd, EDIT_ID, hinst, None)
    user32.CreateWindowExW(
        0, "BUTTON", "Press me", WS_CHILD | WS_VISIBLE | WS_TABSTOP, 10, 145, 120, 32,
        hwnd, BUTTON_ID, hinst, None,
    )  # fmt: skip
    user32.CreateWindowExW(
        0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_PASSWORD,
        150, 148, 240, 28, hwnd, PASSWORD_ID, hinst, None,
    )  # fmt: skip
    user32.SetTimer(hwnd, 1, LIFETIME_MS, None)
    if with_menu:
        user32.SetTimer(hwnd, MENU_TIMER_ID, MENU_DELAY_MS, None)
    user32.ShowWindow(hwnd, 5)
    user32.SetForegroundWindow(hwnd)  # best effort; Windows may refuse
    print(f"READY {os.getpid()} {hwnd}", flush=True)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
