"""Phase 9e step 1, test A: can Ghost always know, or make Windows refuse, when a delete would be
permanent? NOT part of Ghost. It measures; see `docs/plans/phase-9e-spike.md`.

Every delete call runs in a child process started on a desktop that is never shown, so a shell
dialog cannot reach the owner's screen (the parent sees it, and ends the child). It deletes only
files it made itself. It never empties the Recycle Bin, prints nothing about other items in it,
takes its own items out again (matched by their exact made-up original path) and compares the item
count before and after. It changes no Windows setting. Windows only, stdlib ctypes only.

    uv run --no-sync python tools/spikes/bin_probe.py             # about 1 minute
    uv run --no-sync python tools/spikes/bin_probe.py --oversize  # also the sparse too-big file
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import winreg
from ctypes import POINTER, WINFUNCTYPE, byref, c_void_p, wintypes
from pathlib import Path

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
ole32 = ctypes.OleDLL("ole32")

FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO = 0x4, 0x10, 0x40
FOF_NOERRORUI, FOF_WANTNUKEWARNING = 0x400, 0x4000
QUIET = FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI
FOFX_RECYCLEONDELETE, FOFX_EARLYFAILURE = 0x80000, 0x100000
TSF_DELETE_RECYCLE_IF_POSSIBLE = 0x80
E_ABORT = -2147467260  # 0x80004004
CASE_TIMEOUT_S = 8


def hexs(value: int) -> str:
    return f"0x{value & 0xFFFFFFFF:08X}"


# --- the child: one delete call ------------------------------------------------------------------


class GUID(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_ubyte * 16)]

    def __init__(self, text: str) -> None:
        super().__init__()
        ole32.CLSIDFromString(text, byref(self))


CLSID_FileOperation = "{3ad05575-8857-4850-9277-11b85bdb8e09}"
IID_IFileOperation = "{947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8}"
IID_IShellItem = "{43826d1e-e718-42ee-bc55-a1e261c37bfe}"


def method(obj: c_void_p, index: int, *argtypes):  # type: ignore[no-untyped-def]
    """The COM method at `index` of the object's table, as a function returning the HRESULT."""
    table = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    call = WINFUNCTYPE(ctypes.c_long, c_void_p, *argtypes)(table[index])
    return lambda *args: call(obj, *args)


def shell_path(item: int | None) -> str | None:
    """IShellItem::GetDisplayName(SIGDN_FILESYSPATH)."""
    if not item:
        return None
    text = c_void_p()
    hr = method(c_void_p(item), 5, ctypes.c_uint, POINTER(c_void_p))(0x80058000, byref(text))
    if hr:
        return None
    value = ctypes.wstring_at(text)
    ctypes.windll.ole32.CoTaskMemFree(text)
    return value


class Sink:
    """An IFileOperationProgressSink made with ctypes. `rule`: "watch" (let everything run),
    "abort" (refuse every delete) or "require" (refuse what Windows does not mean to recycle)."""

    def __init__(self, rule: str) -> None:
        self.rule = rule
        self.pre: list[str] = []
        self.post: list[dict] = []
        v, u, p, s = c_void_p, ctypes.c_uint, POINTER(c_void_p), wintypes.LPCWSTR
        hr = ctypes.c_long
        shapes: list[tuple[list, object]] = [
            ([v, p], self._query),
            ([], lambda *_: 1),
            ([], lambda *_: 1),
            ([], None),  # StartOperations
            ([hr], None),  # FinishOperations
            ([u, v, s], None),
            ([u, v, s, hr, v], None),
            ([u, v, v, s], None),
            ([u, v, v, s, hr, v], None),
            ([u, v, v, s], None),
            ([u, v, v, s, hr, v], None),
            ([u, v], self._pre_delete),  # 11
            ([u, v, hr, v], self._post_delete),  # 12
            ([u, v, s], None),
            ([u, v, s, s, u, hr, v], None),
            ([u, u], None),
            ([], None),
            ([], None),
            ([], None),
        ]
        self._keep = [WINFUNCTYPE(hr, v, *args)(fn or (lambda *_: 0)) for args, fn in shapes]
        self._table = (v * len(self._keep))(*[ctypes.cast(f, v).value for f in self._keep])
        self._object = v(ctypes.addressof(self._table))
        self.pointer = v(ctypes.addressof(self._object))

    def _query(self, this, _iid, out):  # type: ignore[no-untyped-def]
        out[0] = this
        return 0

    def _pre_delete(self, _this, flags, item):  # type: ignore[no-untyped-def]
        self.pre.append(hexs(flags))
        refuse = self.rule == "abort" or (
            self.rule == "require" and not flags & TSF_DELETE_RECYCLE_IF_POSSIBLE
        )
        return E_ABORT if refuse else 0

    def _post_delete(self, _this, flags, _item, hr, new):  # type: ignore[no-untyped-def]
        self.post.append({"flags": hexs(flags), "hr": hexs(hr), "in_bin_as": shell_path(new)})
        return 0


def ifileoperation(path: str, flags: int, rule: str) -> dict:
    ole32.CoInitializeEx(None, 2)  # apartment threaded
    op = c_void_p()
    ole32.CoCreateInstance(
        byref(GUID(CLSID_FileOperation)), None, 1, byref(GUID(IID_IFileOperation)), byref(op)
    )
    item = c_void_p()
    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        c_void_p,
        c_void_p,
        POINTER(c_void_p),
    ]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
    hr = shell32.SHCreateItemFromParsingName(path, None, byref(GUID(IID_IShellItem)), byref(item))
    if hr:
        return {"item_hr": hexs(hr)}
    sink = Sink(rule)
    set_hr = method(op, 5, wintypes.DWORD)(flags)
    add_hr = method(op, 18, c_void_p, c_void_p)(item, sink.pointer)
    run_hr = method(op, 21)()
    aborted = wintypes.BOOL()
    method(op, 22, POINTER(wintypes.BOOL))(byref(aborted))
    return {
        "set_hr": hexs(set_hr),
        "add_hr": hexs(add_hr),
        "perform_hr": hexs(run_hr),
        "aborted": bool(aborted.value),
        "pre": sink.pre,
        "post": sink.post,
    }


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", ctypes.c_uint),
        ("pFrom", c_void_p),
        ("pTo", c_void_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def shfileoperation(path: str, flags: int) -> dict:
    source = ctypes.create_unicode_buffer(path + "\0\0")
    op = SHFILEOPSTRUCTW(None, 3, ctypes.cast(source, c_void_p), None, flags, False, None, None)
    code = shell32.SHFileOperationW(byref(op))
    return {"return": hexs(code), "aborted": bool(op.fAnyOperationsAborted)}


# --- the parent: the hidden desktop, the bin, the cases ------------------------------------------


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("numbers", wintypes.DWORD * 8),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", c_void_p),
        ("handles", wintypes.HANDLE * 3),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("process", wintypes.HANDLE),
        ("thread", wintypes.HANDLE),
        ("pid", wintypes.DWORD),
        ("tid", wintypes.DWORD),
    ]


DESKTOP = f"ghost-bin-probe-{os.getpid()}"
ENUM = WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.CreateDesktopW.restype = wintypes.HANDLE
user32.CreateDesktopW.argtypes = [
    wintypes.LPCWSTR,
    c_void_p,
    c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    c_void_p,
]
user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, ENUM, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
k32.CloseHandle.argtypes = [wintypes.HANDLE]


def windows_on(desktop: int) -> list[str]:
    found: list[str] = []

    def one(hwnd, _):  # type: ignore[no-untyped-def]
        if user32.IsWindowVisible(hwnd):
            cls, title = ctypes.create_unicode_buffer(128), ctypes.create_unicode_buffer(200)
            user32.GetClassNameW(hwnd, cls, 128)
            user32.GetWindowTextW(hwnd, title, 200)
            found.append(f"{cls.value}: {title.value}")
        return True

    user32.EnumDesktopWindows(desktop, ENUM(one), 0)
    return found


def run_hidden(desktop: int, spec: dict, work: Path) -> dict:
    """Run one delete in a child on the hidden desktop. A window there means a dialog."""
    spec_file, out_file = work / "spec.json", work / "out.json"
    out_file.unlink(missing_ok=True)
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = f"WinSta0\\{DESKTOP}"
    pi = PROCESS_INFORMATION()
    exe = getattr(sys, "_base_executable", sys.executable)
    line = subprocess.list2cmdline(
        [exe, "-I", str(Path(__file__).resolve()), "--child", str(spec_file), str(out_file)]
    )
    command = ctypes.create_unicode_buffer(line)
    if not k32.CreateProcessW(
        exe, command, None, None, False, 0x08000000, None, None, byref(si), byref(pi)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    seen: list[str] = []
    start = time.monotonic()
    try:
        while k32.WaitForSingleObject(pi.process, 100) != 0:
            seen = windows_on(desktop) or seen
            waited = time.monotonic() - start
            if waited > CASE_TIMEOUT_S or (seen and waited > 3):
                k32.TerminateProcess(pi.process, 1)
                k32.WaitForSingleObject(pi.process, 5000)
                return {"ended_by_parent": True, "windows": seen}
    finally:
        k32.CloseHandle(pi.process)
        k32.CloseHandle(pi.thread)
    result = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {}
    if seen:
        result["windows"] = seen
    return result


class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("size", ctypes.c_int64), ("items", ctypes.c_int64)]


def query_bin(root: str | None) -> dict:
    """Totals only: how many items and bytes. No names."""
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    hr = shell32.SHQueryRecycleBinW(root, byref(info))
    return {"hr": hexs(hr), "items": info.items, "bytes": info.size}


def reg_value(root: int, key: str, name: str):  # type: ignore[no-untyped-def]
    try:
        with winreg.OpenKey(root, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def bin_settings(drive: str) -> dict:
    name = ctypes.create_unicode_buffer(64)
    k32.GetVolumeNameForVolumeMountPointW(drive, name, 64)
    guid = name.value[name.value.find("{") : name.value.find("}") + 1]
    base = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket"
    hkcu, hklm = winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE
    policy = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
    return {
        "drive_type": k32.GetDriveTypeW(drive),  # 3 fixed, 2 removable, 4 network
        "volume_guid_found": bool(guid),
        "MaxCapacity_MB": reg_value(hkcu, rf"{base}\Volume\{guid}", "MaxCapacity"),
        "NukeOnDelete": reg_value(hkcu, rf"{base}\Volume\{guid}", "NukeOnDelete"),
        "policy_NoRecycleFiles_HKCU": reg_value(hkcu, policy, "NoRecycleFiles"),
        "policy_NoRecycleFiles_HKLM": reg_value(hklm, policy, "NoRecycleFiles"),
    }


def bin_folder(drive: str) -> Path | None:
    out = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True
    ).stdout
    sid = out.strip().split(",")[-1].strip('"')
    folder = Path(drive) / "$Recycle.Bin" / sid
    return folder if folder.is_dir() else None


def original_path(meta: Path) -> tuple[int, str] | None:
    """(size, original path) from a `$I` file (version 2), or None."""
    try:
        raw = meta.read_bytes()
        version, size = struct.unpack_from("<qq", raw, 0)
        if version != 2:
            return None
        (chars,) = struct.unpack_from("<i", raw, 24)
        return size, raw[28 : 28 + 2 * chars].decode("utf-16-le").rstrip("\0")
    except (OSError, struct.error, UnicodeError):
        return None


def mine_in_bin(folder: Path, made: set[str]) -> dict[Path, str]:
    """`$I` files whose original path is exactly one this probe made. Others are not reported."""
    wanted = {m.lower(): m for m in made}
    found = {}
    for meta in folder.glob("$I*"):
        record = original_path(meta)
        if record and record[1].lower() in wanted:
            found[meta] = wanted[record[1].lower()]
    return found


def long_name(path: str) -> str:
    return path if path.startswith("\\\\?\\") else "\\\\?\\" + path


def make(path: str, data: bytes = b"made-up\n") -> str:
    with open(long_name(path), "wb") as f:
        f.write(data)
    return path


def exists(path: str) -> bool:
    return os.path.exists(long_name(path))


def open_handle(path: str, share: int) -> int:
    k32.CreateFileW.restype = wintypes.HANDLE
    return k32.CreateFileW(path, 0x80000000, share, None, 3, 0x80, None)


def make_sparse(path: str, size: int) -> bool:
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(path, 0x40000000, 0, None, 2, 0x80, None)
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        c_void_p,
        wintypes.DWORD,
        c_void_p,
        wintypes.DWORD,
        POINTER(wintypes.DWORD),
        c_void_p,
    ]
    k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_int64, c_void_p, wintypes.DWORD]
    k32.SetEndOfFile.argtypes = [wintypes.HANDLE]
    got = wintypes.DWORD()
    ok = (
        k32.DeviceIoControl(handle, 0x900C4, None, 0, None, 0, byref(got), None)  # SET_SPARSE
        and k32.SetFilePointerEx(handle, size, None, 0)
        and k32.SetEndOfFile(handle)
    )
    k32.CloseHandle(handle)
    return bool(ok)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", nargs=2)
    parser.add_argument("--oversize", action="store_true")
    args = parser.parse_args()
    if args.child:
        spec = json.loads(Path(args.child[0]).read_text(encoding="utf-8"))
        if spec["api"] == "ifo":
            result = ifileoperation(spec["path"], spec["flags"], spec["rule"])
        else:
            result = shfileoperation(spec["path"], spec["flags"])
        Path(args.child[1]).write_text(json.dumps(result), encoding="utf-8")
        return

    sys.stdout.reconfigure(encoding="utf-8")
    work = Path(tempfile.mkdtemp(prefix="ghost-bin-probe-")).resolve()
    drive = work.drive + "\\"
    home = str(Path.home())
    made: set[str] = set()
    desktop = user32.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    letter = None

    def say(title: str, value: object) -> None:
        text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        text = text.replace(json.dumps(home)[1:-1], "%USERPROFILE%").replace(home, "%USERPROFILE%")
        # the bin's folder is named after the account
        if "$Recycle.Bin" in text and "S-1-5-21-" in text:
            head, _, tail = text.partition("S-1-5-21-")
            text = head + "<sid>" + tail[tail.find("\\") :]
        print(f"{title:38} {text}", flush=True)

    before = query_bin(None)
    say("windows", sys.getwindowsversion().build)
    say("bin before (all drives)", before)
    say("bin of this drive", query_bin(drive))
    say("settings (read only)", bin_settings(drive))
    folder = bin_folder(drive)
    say("bin folder found", bool(folder))
    recycle = QUIET | FOF_ALLOWUNDO
    modern = recycle | FOFX_RECYCLEONDELETE | FOFX_EARLYFAILURE

    def case(label: str, path: str, api: str, flags: int, rule: str = "require") -> dict:
        made.add(path)
        result = run_hidden(desktop, dict(api=api, path=path, flags=flags, rule=rule), work)
        result["source_exists_after"] = exists(path)
        in_bin = [m for m, p in mine_in_bin(folder, {path}).items()] if folder else []
        result["items_in_bin_for_path"] = len(in_bin)
        for post in result.get("post", []):
            reported = post.get("in_bin_as")
            if reported:
                r = Path(reported)
                meta = r.with_name("$I" + r.name[2:])
                record = original_path(meta)
                post["R_exists"] = r.exists()
                post["I_names_the_path"] = bool(record) and record[1].lower() == path.lower()
        say(label, result)
        return result

    def restore(label: str) -> None:
        """Take out every item this probe put there: `$R` renamed back, `$I` removed."""
        for meta, path in (mine_in_bin(folder, made) if folder else {}).items():
            r = meta.with_name("$R" + meta.name[2:])
            try:
                os.rename(r, long_name(path))  # never overwrites on Windows
                meta.unlink()
                say(label, f"restored {Path(path).name[:40]!r}: {exists(path)}")
            except OSError as e:
                say(label, f"NOT restored: {type(e).__name__} {e.winerror}")

    try:
        p = make(str(work / "normal.txt"))
        case("normal / IFO abort sink", p, "ifo", modern, "abort")
        case("normal / IFO require", p, "ifo", modern)
        restore("  restore by rename")
        case("normal / IFO ALLOWUNDO only", p, "ifo", recycle)
        restore("  restore by rename")
        case("normal / IFO no recycle flag", p, "ifo", QUIET)
        case("  the same, abort sink", make(p), "ifo", QUIET, "abort")
        case("normal / SHFileOp ALLOWUNDO", make(p), "shfo", recycle)
        restore("  restore by rename")
        case("normal / SHFileOp +NUKEWARNING", p, "shfo", recycle | FOF_WANTNUKEWARNING)
        restore("  restore by rename")

        p = make(str(work / "normal.txt"))
        case("normal / IFO require +NUKEWARNING", p, "ifo", modern | FOF_WANTNUKEWARNING)
        restore("  restore by rename")
        from ghost import platform as gp

        with gp.watch_path(p) as pin:  # Ghost's R5 handle, held across the delete
            case("normal, R5 handle held", p, "ifo", modern | FOF_WANTNUKEWARNING)
            say("  the handle now names the $R file", "$R" in pin.where())
        restore("  restore by rename")

        odd = make(str(work / " odd $R name; a&b %TEMP% ünï 中.txt"))
        case("odd name", odd, "ifo", modern)
        ro = make(str(work / "readonly.txt"))
        os.chmod(ro, 0o444)
        case("read-only", ro, "ifo", modern)
        restore("  restore by rename")
        if exists(ro):
            os.chmod(ro, 0o666)

        deep = str(work / ("d" * 100) / ("e" * 100))
        os.makedirs(long_name(deep))
        long = make(deep + "\\" + "f" * 80 + ".txt")
        say("long path length", len(long))
        case("long path", long, "ifo", modern)
        case("long path, \\\\?\\ prefix", long_name(long), "ifo", modern, "abort")

        held = make(str(work / "held.txt"))
        for share, name in ((0x0, "no sharing"), (0x3, "read+write"), (0x7, "with delete")):
            make(held)
            h = open_handle(held, share)
            case(f"open elsewhere ({name})", held, "ifo", modern)
            k32.CloseHandle(h)
            restore("  restore by rename")

        first = make(str(work / "hard-a.txt"))
        os.link(first, str(work / "hard-b.txt"))
        case("hard link (one of two names)", first, "ifo", modern)
        say("  other name still there", exists(str(work / "hard-b.txt")))
        restore("  restore by rename")

        # a drive with no bin: a subst letter on a made-up folder. Refusal only, nothing is let run
        sub = work / "substdir"
        sub.mkdir()
        for c in "QRSTUVW":
            if not os.path.exists(c + ":\\"):
                subprocess.run(["subst", c + ":", str(sub)], check=True, capture_output=True)
                letter = c + ":"
                break
        s = make(letter + "\\on-subst.txt")
        say("subst: SHQueryRecycleBin", query_bin(letter + "\\"))
        say("subst: settings", bin_settings(letter + "\\"))
        case("subst / IFO abort sink, modern", s, "ifo", modern, "abort")
        case("subst / IFO abort sink, ALLOWUNDO", s, "ifo", recycle, "abort")
        nuke = recycle | FOF_WANTNUKEWARNING
        case("subst / IFO +NUKEWARNING, abort", s, "ifo", nuke, "abort")

        if args.oversize:
            settings = bin_settings(drive)
            cap = settings["MaxCapacity_MB"]
            if not cap:
                say("oversize", "no MaxCapacity value: not run")
            else:
                big = str(work / "too-big.bin")
                size = (cap + 4096) * 1024 * 1024
                say("oversize: sparse file made", make_sparse(big, size))
                say("oversize: logical size > quota", os.path.getsize(big) > cap * 1048576)
                case("oversize / abort sink", big, "ifo", modern, "abort")
                # does Windows itself call it too big? A dialog (hidden desktop) means yes
                warned = case(
                    "oversize / SHFileOp +NUKEWARNING",
                    big,
                    "shfo",
                    FOF_SILENT | FOF_ALLOWUNDO | FOF_WANTNUKEWARNING,
                )
                restore("  restore by rename")
                if warned.get("ended_by_parent") and warned["source_exists_after"]:
                    # Windows says it cannot be recycled, so letting it run adds nothing to the
                    # bin (and pushes nothing of the owner's out of it)
                    case("oversize / IFO require, modern", big, "ifo", modern)
                    if not exists(big):
                        make_sparse(big, size)
                    case("oversize / IFO +NUKEWARNING require", big, "ifo", modern | nuke)
                    if not exists(big):
                        make_sparse(big, size)
                    case("oversize / SHFileOp ALLOWUNDO quiet", big, "shfo", recycle)
                restore("  restore by rename")
    finally:
        restore("cleanup")
        if letter:
            subprocess.run(["subst", letter, "/d"], capture_output=True)
        left = mine_in_bin(folder, made) if folder else {}
        say("own items left in bin", len(left))
        after = query_bin(None)
        say("bin after (all drives)", after)
        say("item count unchanged", after["items"] == before["items"])
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop(desktop)
        for root, _dirs, files in os.walk(long_name(str(work))):
            for name in files:
                os.chmod(os.path.join(root, name), 0o666)
        shutil.rmtree(long_name(str(work)), ignore_errors=True)
        say("work folder removed", not work.exists())


if __name__ == "__main__":
    main()
