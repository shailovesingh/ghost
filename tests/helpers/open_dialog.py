"""A Ghost-owned process that shows the standard Windows Open dialog (Windows only, ctypes).

    python open_dialog.py <initial_folder> [open|save]

The dialog is the common file dialog hosted *in this process* (class `#32770`), so it contains
the same shell file browser (address band, folder tree, file list, File name box) that File
Explorer has. It prints `READY <pid>` just before it blocks in the dialog, and exits by itself
after two minutes. The desktop tests start it as a subprocess on an empty temporary folder, read
it, and kill it by pid. Nothing is ever typed into it.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import wintypes


class OPENFILENAMEW(ctypes.Structure):
    _fields_ = [
        ("lStructSize", wintypes.DWORD),
        ("hwndOwner", wintypes.HWND),
        ("hInstance", wintypes.HINSTANCE),
        ("lpstrFilter", wintypes.LPCWSTR),
        ("lpstrCustomFilter", wintypes.LPWSTR),
        ("nMaxCustFilter", wintypes.DWORD),
        ("nFilterIndex", wintypes.DWORD),
        ("lpstrFile", wintypes.LPWSTR),
        ("nMaxFile", wintypes.DWORD),
        ("lpstrFileTitle", wintypes.LPWSTR),
        ("nMaxFileTitle", wintypes.DWORD),
        ("lpstrInitialDir", wintypes.LPCWSTR),
        ("lpstrTitle", wintypes.LPCWSTR),
        ("Flags", wintypes.DWORD),
        ("nFileOffset", wintypes.WORD),
        ("nFileExtension", wintypes.WORD),
        ("lpstrDefExt", wintypes.LPCWSTR),
        ("lCustData", wintypes.LPARAM),
        ("lpfnHook", ctypes.c_void_p),
        ("lpTemplateName", wintypes.LPCWSTR),
        ("pvReserved", ctypes.c_void_p),
        ("dwReserved", wintypes.DWORD),
        ("FlagsEx", wintypes.DWORD),
    ]


def main() -> int:
    folder = sys.argv[1]
    save = sys.argv[2:3] == ["save"]
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    threading.Timer(120, lambda: os._exit(0)).start()  # never outlive an interrupted test run
    buf = ctypes.create_unicode_buffer(260)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = "All files\0*.*\0\0"
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = 260
    ofn.lpstrInitialDir = folder
    ofn.lpstrTitle = "Ghost test dialog"
    # OFN_PATHMUSTEXIST, plus OFN_FILEMUSTEXIST (open) or OFN_OVERWRITEPROMPT (save)
    ofn.Flags = 0x00000800 | (0x00000002 if save else 0x00001000)
    print(f"READY {os.getpid()}", flush=True)
    comdlg32 = ctypes.WinDLL("comdlg32")
    show = comdlg32.GetSaveFileNameW if save else comdlg32.GetOpenFileNameW
    show.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    show(ctypes.byref(ofn))
    return 0


if __name__ == "__main__":
    sys.exit(main())
