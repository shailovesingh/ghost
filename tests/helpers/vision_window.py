"""A Ghost-owned window with ten controls for the vision eval (Windows only, stdlib ctypes).

    python vision_window.py <title> [x y]

Control ids are the automation ids the eval looks them up by. Some controls have a name (three
push buttons, a check box, a text label); the others are only a colour or an empty box:

    201 button "Save"        202 button "Cancel"       203 button "Search"
    204 check box "Remember me"                        205 an empty text box
    206 red square           207 green square          208 blue square         209 yellow square
    210 text "Order 4417 ready"

It prints `READY <pid> <hwnd>` once visible and closes itself after ten minutes. The tests start
it as a subprocess and kill it by pid; they never touch any other window.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

from target_window import (
    WNDCLASSW,
    WNDPROC,
    WS_BORDER,
    WS_CHILD,
    WS_OVERLAPPEDWINDOW,
    WS_TABSTOP,
    WS_VISIBLE,
    _declare,
    kernel32,
    user32,
)

gdi32 = ctypes.WinDLL("gdi32")
BS_AUTOCHECKBOX, SS_LEFT = 0x3, 0x0
WM_DESTROY, WM_TIMER = 0x0002, 0x0113
LIFETIME_MS = 600_000
SWATCHES = {206: (255, 0, 0), 207: (0, 170, 0), 208: (0, 0, 255), 209: (255, 220, 0)}


def main() -> int:
    title = sys.argv[1] if len(sys.argv) > 1 else "Ghost Vision Eval"
    x, y = (int(sys.argv[2]), int(sys.argv[3])) if len(sys.argv) > 3 else (300, 200)
    _declare()
    gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
    gdi32.CreateSolidBrush.restype = wintypes.HANDLE
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

    @WNDPROC
    def wndproc(hwnd, msg, wparam, lparam):  # noqa: ANN001
        if msg == WM_TIMER:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    hinst = kernel32.GetModuleHandleW(None)

    def register(name: str, brush) -> str:
        cls = WNDCLASSW()
        cls.lpfnWndProc = wndproc
        cls.hInstance = hinst
        cls.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))
        cls.hbrBackground = brush
        cls.lpszClassName = name
        if not user32.RegisterClassW(ctypes.byref(cls)):
            raise ctypes.WinError(ctypes.get_last_error())
        return name

    main_class = register("GhostVisionEval", ctypes.c_void_p(6))  # COLOR_WINDOW + 1
    hwnd = user32.CreateWindowExW(
        0, main_class, title, WS_OVERLAPPEDWINDOW | WS_VISIBLE, x, y, 600, 380, None, None, hinst,
        None,
    )  # fmt: skip
    if not hwnd:
        raise ctypes.WinError(ctypes.get_last_error())

    def child(cls: str, text: str, style: int, cid: int, box: tuple[int, int, int, int]) -> None:
        user32.CreateWindowExW(
            0, cls, text, WS_CHILD | WS_VISIBLE | style, *box, hwnd, cid, hinst, None
        )

    child("BUTTON", "Save", WS_TABSTOP, 201, (20, 20, 110, 36))
    child("BUTTON", "Cancel", WS_TABSTOP, 202, (150, 20, 110, 36))
    child("BUTTON", "Search", WS_TABSTOP, 203, (280, 20, 110, 36))
    child("BUTTON", "Remember me", WS_TABSTOP | BS_AUTOCHECKBOX, 204, (410, 24, 160, 28))
    child("EDIT", "", WS_BORDER | WS_TABSTOP, 205, (20, 80, 320, 28))
    child("STATIC", "Order 4417 ready", SS_LEFT, 210, (20, 130, 320, 28))
    for i, (cid, (r, g, b)) in enumerate(SWATCHES.items()):
        name = register(f"GhostSwatch{cid}", gdi32.CreateSolidBrush(r | (g << 8) | (b << 16)))
        child(name, "", 0, cid, (20 + i * 90, 190, 70, 70))

    user32.SetTimer(hwnd, 1, LIFETIME_MS, None)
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
