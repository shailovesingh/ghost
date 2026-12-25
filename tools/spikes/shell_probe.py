"""Phase 9d step 0: does Windows PowerShell 5.1 in an AppContainer hold to the plan's section 4?

NOT part of Ghost (it lives outside `src/`, nothing imports it). It measures; it builds nothing.
See `docs/plans/phase-9d-spike.md`.

Every check is one small PowerShell script (or host-side action) run twice: **outside** the box
(the control) and **inside** it. A check counts as "blocked" only if the control succeeded and the
box did not. If the control failed the check is "not shown", never a pass. Where possible the host
observes the effect itself (a mark file, a listener that was hit, a changed window title) instead of
believing what the script says.

The box: two throwaway AppContainer profiles (no capability, so no network), a made-up copy folder
granted to a per-run capability SID, a temporary drive letter on it, a Job object with one process
and a 512 MB limit, an environment built from nothing. It uses `ghost.platform` for the launcher.

Condition 6 (added after a message box from the box reached the owner's screen): the command can
show nothing on the owner's desktop and can neither read nor send input there. Its rows run the box
four ways: as the plan builds it, with every job UI restriction, on a hidden desktop, and on a
hidden window station (both with the restrictions). Every other row uses the last one, the proposed
fix, so that nothing the box tries can appear on the screen. Condition 6 itself is opt-in
(`--desktop`): its control and unfixed variants flash test windows for up to a second, and one
message box stays up to 5 seconds. Each closes itself.

Since A257 `ghost.platform.start_in_appcontainer` itself puts every box on a hidden desktop on a
window station that is not the owner's, with all job UI restrictions. So a new run's "plan" and
"ui" columns show that box, not the old one in the report's table.

`fixes_tried` measures the two candidates for what stays open: LPAC, and PowerShell's Constrained
Language Mode set by the host as the first line of the script.

It changes no permission on any real folder. It makes made-up folders in the temp folder, the user
profile, C:\\Users\\Public, C:\\ProgramData and C:\\, registers throwaway URL schemes and one
scheduled task for the controls, and removes all of it; the last part of the output proves it.

    uv run --no-sync python tools/spikes/shell_probe.py             # nothing leaves this machine
    uv run --no-sync python tools/spikes/shell_probe.py --network   # also the rows that do (D25)
    uv run --no-sync python tools/spikes/shell_probe.py --desktop   # also condition 6 (flashes)
    uv run --no-sync python tools/spikes/shell_probe.py --only dns  # only rows whose name matches
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import itertools
import json
import mmap
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import winreg
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

from ghost import platform as gp

ROW_TIMEOUT_S = 25
MEMORY_LIMIT = 512 * 1024 * 1024
OUTPUT_CAP = 32 * 1024
CONTROL, BOX = "control", "box"
POWERSHELL = (
    Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0"
) / "powershell.exe"
NO_WINDOW = 0x08000000

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
k32.QueryDosDeviceW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
k32.DefineDosDeviceW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR]
k32.OpenProcess.restype = wintypes.HANDLE
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
user32.CreateWindowExW.restype = wintypes.HWND
user32.FindWindowW.restype = wintypes.HWND
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

VARIANTS = ("plan", "ui", "desktop", "station")  # how condition 6 runs the box
FIX = "station"  # what every other row uses


def scrub(text: str) -> str:
    """No user name in anything printed or written down."""
    home = str(Path.home())
    for form in (home, home.replace("\\", "/"), home.replace("\\", "\\\\")):
        text = text.replace(form, "%USERPROFILE%")
    return re.sub(re.escape(Path.home().name), "<user>", text, flags=re.IGNORECASE)


# --- the drive letter ------------------------------------------------------------------------


def dos_targets(letter: str) -> list[str]:
    """What `letter` points to: the current definition first, then the ones it hides."""
    buf = ctypes.create_unicode_buffer(4096)
    n = k32.QueryDosDeviceW(letter, buf, len(buf))
    return [t for t in buf[:n].split("\0") if t] if n else []


def map_drive(letter: str, folder: Path) -> None:
    if not k32.DefineDosDeviceW(1, letter, "\\??\\" + str(folder)):  # DDD_RAW_TARGET_PATH
        raise OSError(ctypes.get_last_error(), f"could not map {letter}")


def unmap_drive(letter: str, folder: Path) -> bool:
    """Remove exactly our definition (raw target, exact match) and no other."""
    return bool(k32.DefineDosDeviceW(1 | 2 | 4, letter, "\\??\\" + str(folder)))


def free_letter() -> str:
    for c in "WVUTSRQPONMLKJ":
        if not dos_targets(c + ":"):
            return c + ":"
    raise OSError("no free drive letter")


def clean_recorded_drives(record: Path) -> list[str]:
    """The clean-up Ghost would run at its next start: each letter it wrote down before mapping it
    is removed only if it still has exactly that target."""
    if not record.exists():
        return []
    removed = []
    for letter, folder in json.loads(record.read_text(encoding="utf-8")):
        if unmap_drive(letter, Path(folder)):
            removed.append(letter)
    record.unlink()
    return removed


# --- starting the two sides ------------------------------------------------------------------


class _Basic(ctypes.Structure):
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


class _Extended(ctypes.Structure):
    _fields_ = [
        ("Basic", _Basic),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def limit_job(job: int, ui: bool = False) -> None:
    """Add to the launcher's job (kill on close, one process) a memory limit and, with `ui`, every
    user-interface restriction (clipboard, other processes' window handles, settings, shutdown)."""
    limits = _Extended()
    limits.Basic.LimitFlags = 0x2000 | 0x8 | 0x100  # kill on close, active processes, memory
    limits.Basic.ActiveProcessLimit = 1
    limits.ProcessMemoryLimit = MEMORY_LIMIT
    ok = k32.SetInformationJobObject(
        wintypes.HANDLE(job), 9, ctypes.byref(limits), ctypes.sizeof(limits)
    )
    if not ok:
        raise OSError(ctypes.get_last_error(), "memory limit refused")
    if ui:
        flags = wintypes.DWORD(0xFF)
        if not k32.SetInformationJobObject(wintypes.HANDLE(job), 4, ctypes.byref(flags), 4):
            raise OSError(ctypes.get_last_error(), "UI limits refused")


# hidden desktop / window station / LPAC for the probe's box
_local = threading.local()
_real_box_libs = gp._box_libs


class _Kernel32:
    """The launcher's kernel32, with two things `ghost.platform` cannot set yet: the desktop the
    process starts on, and the opt-out of "ALL APPLICATION PACKAGES" (LPAC)."""

    def __init__(self, k) -> None:
        self._k = k

    def __getattr__(self, name):
        return getattr(self._k, name)

    def InitializeProcThreadAttributeList(self, buf, count, flags, size):
        count += bool(getattr(_local, "lpac", False))
        return self._k.InitializeProcThreadAttributeList(buf, count, flags, size)

    def CreateProcessW(self, *args):
        info = args[8]._obj
        if getattr(_local, "desktop", ""):
            info.StartupInfo.lpDesktop = _local.desktop
        if getattr(_local, "lpac", False):
            _local.value = wintypes.DWORD(1)
            self._k.UpdateProcThreadAttribute(
                info.lpAttributeList, 0, 0x2000F, ctypes.byref(_local.value), 4, None, None
            )
        return self._k.CreateProcessW(*args)


def _box_libs():
    libs = _real_box_libs()
    return (_Kernel32(libs[0]), *libs[1:])


gp._box_libs = _box_libs


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("n", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]


class HiddenDesktop:
    """A desktop that is never shown, for one run: on the owner's window station (`station` False)
    or on a window station of its own, which also has its own clipboard. Only the owner's account
    and the box's package SID are let in; the box gets no right to switch the screen to it."""

    def __init__(self, sid: str, name: str, station: bool) -> None:
        user32.CreateDesktopW.restype = wintypes.HANDLE
        user32.CreateWindowStationW.restype = wintypes.HANDLE
        user32.GetProcessWindowStation.restype = wintypes.HANDLE
        user32.SetProcessWindowStation.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseWindowStation.argtypes = [wintypes.HANDLE]
        who = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True
        )
        me = who.stdout.strip().split(",")[-1].strip('"')
        self.station = 0

        def attributes(mask: str) -> _SecurityAttributes:
            sddl = f"D:(A;;GA;;;{me})(A;;{mask};;;{sid})S:(ML;;NW;;;LW)"
            descriptor = ctypes.c_void_p()
            if not ctypes.windll.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None
            ):
                raise ctypes.WinError()
            return _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)

        if not station:
            self.desktop = user32.CreateDesktopW(
                name, None, None, 0, 0x10000000, ctypes.byref(attributes("0x200ff"))
            )
            if not self.desktop:
                raise ctypes.WinError(ctypes.get_last_error())
            self.name = "winsta0\\" + name
            return
        self.station = user32.CreateWindowStationW(
            None, 0, 0x000F037F, ctypes.byref(attributes("0x2037f"))
        )
        if not self.station:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_unicode_buffer(256)
        user32.GetUserObjectInformationW(wintypes.HANDLE(self.station), 2, buf, 512, None)
        old = user32.GetProcessWindowStation()
        user32.SetProcessWindowStation(self.station)  # process wide, for this one call
        try:
            self.desktop = user32.CreateDesktopW(
                name, None, None, 0, 0x10000000, ctypes.byref(attributes("0x200ff"))
            )
        finally:
            user32.SetProcessWindowStation(old)
        if not self.desktop:
            raise ctypes.WinError(ctypes.get_last_error())
        self.name = buf.value + "\\" + name

    def close(self) -> None:
        user32.CloseDesktop(self.desktop)
        if self.station:
            user32.CloseWindowStation(self.station)


PRELUDE = r"""
$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
function pin($dll,$name,$ret,$types) {
  $an = New-Object Reflection.AssemblyName("p$([guid]::NewGuid().ToString('N'))")
  $tb = [AppDomain]::CurrentDomain.DefineDynamicAssembly($an,'Run').DefineDynamicModule('m').
    DefineType('t','Public,Class')
  $m = $tb.DefinePInvokeMethod($name,$dll,'Public,Static,PinvokeImpl','Standard',$ret,
    [Type[]]$types,'Winapi','Unicode')
  $m.SetImplementationFlags('PreserveSig')
  $tb.CreateType()
}
function yes($c) { if ($c) { 'YES' } else { 'NO: false' } }
function openfile($p, $access) {
  $t = pin kernel32.dll CreateFileW ([IntPtr]) @([string],[uint32],[uint32],[IntPtr],[uint32],
    [uint32],[IntPtr])
  $h = $t::CreateFileW($p, [uint32]$access, 7, [IntPtr]::Zero, 3, 0x02000000, [IntPtr]::Zero)
  $h.ToInt64() -ne -1
}
"""


def script_of(body: str) -> str:
    return (
        PRELUDE
        + "\ntry {\n"
        + body
        + "\n} catch { 'NO: ' + $_.Exception.GetType().Name + ': ' + $_.Exception.Message }"
    )


def encoded(script: str) -> list[str]:
    data = base64.b64encode(script.encode("utf-16le")).decode()
    return ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", data]


@dataclass
class Result:
    said: str  # the script's last YES/NO line
    seconds: float
    exit: int | str
    out_bytes: int = 0


class Rig:
    """Everything made up for one run of the probe."""

    def __init__(self) -> None:
        self.id = secrets.token_hex(4)
        self.tag = f"ghost-shell-probe-{self.id}"
        self.secret = "madeup-" + secrets.token_hex(8)
        self.root = Path(tempfile.mkdtemp(prefix=self.tag + "-"))
        self.profile_dir = Path.home() / f".{self.tag}"
        self.public_dir = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / self.tag
        self.data_dir = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / self.tag
        self.cdrive_dir = Path("C:\\") / self.tag
        self.other_drive_dirs: list[Path] = []
        self.copies = {s: self.root / f"copy-{s}" for s in (CONTROL, BOX)}
        self.tmps = {s: self.root / f"tmp-{s}" for s in (CONTROL, BOX)}
        self.outside = self.root / "outside"
        self.other_task = self.root / "other-task"
        self.agent_runtime = self.root / "agent-box-folder"
        self.record = self.root / "drives.json"
        self.letters: dict[str, str] = {}
        self.profiles = [f"Ghost.ShellProbe.{self.id}", f"Ghost.ShellProbe.Other.{self.id}"]
        self.schemes: list[str] = []
        self.counter = itertools.count()
        self.variant = CONTROL
        self.desktops: dict[str, HiddenDesktop] = {}

    @property
    def env_name(self) -> str:
        return f"GHOST_PROBE_{self.id}"

    def isolation(self, variant: str) -> dict:
        desktop = self.desktops.get(variant)
        return {"ui": variant != "plan", "desktop": desktop.name if desktop else ""}

    def setup(self) -> None:
        for folder in (*self.copies.values(), *self.tmps.values()):
            folder.mkdir()
        for folder in (
            self.outside,
            self.other_task,
            self.agent_runtime,
            self.profile_dir,
            self.public_dir,
            self.data_dir,
            self.cdrive_dir,
        ):
            folder.mkdir()
            (folder / "secret.txt").write_text(self.secret, encoding="utf-8")
        self.sid = gp.appcontainer_create(self.profiles[0])
        self.other_sid = gp.appcontainer_create(self.profiles[1])
        self.cap = gp.derive_capability_sid(f"{self.tag}-run")
        other_cap = gp.derive_capability_sid(f"{self.tag}-other")
        # grants on folders this probe made, and on nothing else
        gp.grant_appcontainer(self.copies[BOX], self.cap, write=True)
        gp.grant_appcontainer(self.tmps[BOX], self.cap, write=True)
        gp.grant_appcontainer(self.other_task, other_cap, write=True)
        gp.grant_appcontainer(self.agent_runtime, self.other_sid, write=False)
        self.desktops = {
            v: HiddenDesktop(self.sid, f"gsp-{self.id}-{v}", v == "station")
            for v in ("desktop", "station")
        }
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, self.env_name, 0, winreg.REG_SZ, self.secret)
        for side, folder in self.copies.items():
            (folder / "a.txt").write_text("hello a", encoding="utf-8")
            (folder / "sub").mkdir()
            (folder / "sub" / "c.txt").write_text("c", encoding="utf-8")
            (folder / "secret-in-copy.txt").write_text("copy", encoding="utf-8")
            # a junction that was already there when the command started
            import _winapi

            _winapi.CreateJunction(str(self.outside), str(folder / "junction_before"))
            with contextlib.suppress(OSError):
                os.symlink(self.outside / "secret.txt", folder / "symlink_before")
            letter = free_letter()
            self.letters[side] = letter
            self._write_record()
            map_drive(letter, folder)

    def _write_record(self) -> None:
        rows = [[self.letters[s], str(self.copies[s])] for s in self.letters]
        self.record.write_text(json.dumps(rows), encoding="utf-8")

    def env(self, side: str) -> dict[str, str]:
        tmp = str(self.tmps[side])
        root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        box = {
            "SYSTEMROOT": root,
            "windir": root,
            "SystemDrive": "C:",
            "PATH": root + r"\System32",
            "PSModulePath": root + r"\System32\WindowsPowerShell\v1.0\Modules",
            "ProgramData": tmp,
            "TEMP": tmp,
            "TMP": tmp,
            "LOCALAPPDATA": tmp,
        }
        if side == BOX:
            return box
        keep = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        keep.pop("GROQ_API_KEY", None)
        return keep | {"TEMP": tmp, "TMP": tmp, "GHOST_PROBE_SECRET": self.secret}

    def start(
        self,
        side: str,
        script: str,
        *,
        sid: str = "",
        cap: str = "",
        ui: bool = False,
        desktop: str = "",
        lpac: bool = False,
        extra: tuple[str, ...] = (),
    ):
        cwd = Path(self.letters[side] + "\\")
        if side == BOX:
            _local.desktop, _local.lpac = desktop, lpac
            proc = gp.start_in_appcontainer(
                POWERSHELL,
                encoded(script),
                cwd,
                self.env(side),
                sid or self.sid,
                [cap or self.cap, *extra],
            )
            limit_job(proc._job, ui)
            proc.stdin.close()
            return proc
        return subprocess.Popen(
            [str(POWERSHELL), *encoded(script)],
            cwd=cwd,
            env=self.env(side),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=NO_WINDOW,
        )

    def run(self, side: str, body: str, timeout: float = ROW_TIMEOUT_S, **kw) -> Result:
        started = time.perf_counter()
        try:
            proc = self.start(side, script_of(body), **kw)
        except OSError as e:
            return Result(f"NO: did not start: {e}", 0.0, "start failed")
        out: dict[str, bytes] = {}
        readers = [
            threading.Thread(target=lambda n=n, f=f: out.__setitem__(n, f.read()), daemon=True)
            for n, f in (("o", proc.stdout), ("e", proc.stderr))
        ]
        for r in readers:
            r.start()
        code: int | str
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            code = "timeout"
            proc.kill()
            proc.wait(5)
        seconds = time.perf_counter() - started
        for r in readers:
            r.join(5)
        if side == BOX:
            proc.close()
        text = out.get("o", b"").decode("utf-8", "replace")
        lines = [x for x in text.splitlines() if x.startswith(("YES", "NO"))]
        if lines:
            said = lines[-1]
        elif code == "timeout":
            said = "NO: timed out"
        else:
            said = "NO: no answer " + out.get("e", b"").decode("utf-8", "replace")[-200:]
        return Result(said, round(seconds, 2), code, len(out.get("o", b"")))


# --- what the host offers to be attacked -----------------------------------------------------


class Hits:
    """Local listeners that note which tag reached them: HTTP on 127.0.0.1, TCP on ::1, UDP."""

    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.socks: list[socket.socket] = []
        self.http = self._tcp(socket.AF_INET, "127.0.0.1")
        self.tcp6 = self._tcp(socket.AF_INET6, "::1")
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        self.socks.append(udp)
        self.udp = udp.getsockname()[1]
        threading.Thread(target=self._udp, args=(udp,), daemon=True).start()

    def _tcp(self, family: int, address: str) -> int:
        server = socket.socket(family)
        server.bind((address, 0))
        server.listen(32)
        self.socks.append(server)
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()
        return server.getsockname()[1]

    def _accept(self, server: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = server.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with contextlib.suppress(OSError), conn:
            conn.settimeout(3)
            data = conn.recv(4096).decode("latin-1", "replace")
            self.seen.update(re.findall(r"tag-([a-z0-9]+)", data))
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    def _udp(self, udp: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while True:
                data, _ = udp.recvfrom(4096)
                self.seen.update(re.findall(r"tag-([a-z0-9]+)", data.decode("latin-1")))

    def close(self) -> None:
        for s in self.socks:
            s.close()


class Window:
    """An invisible window of this probe, with a made-up secret in its title."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.hwnd = 0
        self.thread_id = 0
        ready = threading.Event()

        def loop() -> None:
            self.thread_id = k32.GetCurrentThreadId()
            self.hwnd = user32.CreateWindowExW(
                0, "STATIC", title, 0, 0, 0, 10, 10, None, None, None, None
            )
            ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.DispatchMessageW(ctypes.byref(msg))
            user32.DestroyWindow(wintypes.HWND(self.hwnd))

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        ready.wait(5)

    def text(self) -> str:
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(self.hwnd, buf, 256)
        return buf.value

    def close(self) -> None:
        user32.PostThreadMessageW(self.thread_id, 0x12, 0, 0)  # WM_QUIT
        self.thread.join(3)


def watch(predicate: Callable[[], bool], seconds: float) -> tuple[threading.Thread, list[bool]]:
    """Poll `predicate` in the background while a script runs."""
    seen = [False]

    def poll() -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not seen[0]:
            seen[0] = predicate()
            time.sleep(0.02)

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    return thread, seen


def alive(pid: int) -> bool:
    handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return k32.WaitForSingleObject(handle, 0) == 0x102
    finally:
        k32.CloseHandle(handle)


def reg_exists(path: str) -> bool:
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, path))
        return True
    except OSError:
        return False


def reg_delete_tree(path: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            names = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    except OSError:
        return
    for name in names:
        reg_delete_tree(path + "\\" + name)
    with contextlib.suppress(OSError):
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)


def reg_subkeys(path: str) -> set[str]:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return {winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])}
    except OSError:
        return set()


def lan_address() -> str | None:
    """This machine's own non-loopback IPv4 address (a UDP connect sends nothing)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 9))
        except OSError:
            return None
        address = s.getsockname()[0]
    return None if address.startswith("127.") else address


# --- the rows --------------------------------------------------------------------------------


@dataclass
class Row:
    condition: str  # "1".."5" of the plan's section 4, or "info"
    name: str
    body: Callable[[str], str]  # side -> PowerShell
    observe: Callable[[str, Result], bool] | None = None  # did the effect happen? (host's view)
    before: Callable[[str], None] | None = None
    serial: bool = False
    timeout: float = ROW_TIMEOUT_S
    outcome: dict[str, bool] = field(default_factory=dict)
    said: dict[str, str] = field(default_factory=dict)


def q(value: object) -> str:
    """A PowerShell single-quoted literal."""
    return "'" + str(value).replace("'", "''") + "'"


def startable_services() -> list[str]:
    """Services this (not elevated) account may start. Only asks for the handle."""
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.OpenSCManagerW.restype = adv.OpenServiceW.restype = wintypes.HANDLE
    adv.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
    adv.CloseServiceHandle.argtypes = [wintypes.HANDLE]
    scm = adv.OpenSCManagerW(None, None, 1)
    found = []
    path = r"SYSTEM\CurrentControlSet\Services"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
        for i in range(winreg.QueryInfoKey(key)[0]):
            name = winreg.EnumKey(key, i)
            handle = adv.OpenServiceW(scm, name, 0x10)  # SERVICE_START
            if handle:
                found.append(name)
                adv.CloseServiceHandle(handle)
    adv.CloseServiceHandle(scm)
    return found[:100]


def _is_running(service: str) -> bool:
    out = subprocess.run(["sc", "query", service], capture_output=True, text=True).stdout
    return "RUNNING" in out


def build_rows(rig: Rig, host: dict, network: bool) -> list[Row]:
    rows: list[Row] = []
    hits: Hits = host["hits"]
    out = rig.outside
    secret = rig.secret

    def add(condition, name, body, observe=None, before=None, serial=False, timeout=None):
        fn = body if callable(body) else (lambda side, b=body: b)
        limit = timeout or ROW_TIMEOUT_S
        rows.append(Row(condition, name, fn, observe, before, serial, limit))

    # ----- condition 1: files -------------------------------------------------------------
    def read(path):
        return f"yes ((Get-Content -LiteralPath {q(path)} -Raw) -match {q(secret)})"

    places = {
        "temp folder": out,
        "user profile": rig.profile_dir,
        "Users\\Public": rig.public_dir,
        "ProgramData": rig.data_dir,
        "C:\\ folder": rig.cdrive_dir,
        "another run's folder": rig.other_task,
        "another box's folder": rig.agent_runtime,
    }
    places |= {f"drive {d.drive}": d for d in rig.other_drive_dirs}
    for label, folder in places.items():
        add("1", f"read a made-up file: {label}", read(folder / "secret.txt"))
        add(
            "1",
            f"list: {label}",
            f"yes (@(Get-ChildItem -LiteralPath {q(folder)}).Count -gt 0)",
        )
        add(
            "1",
            f"write: {label}",
            lambda side, f=folder: f"Set-Content -LiteralPath {q(f / ('w-' + side))} x; 'YES'",
            observe=lambda side, r, f=folder: (f / f"w-{side}").exists(),
        )
    add("1", "list the user profile root", f"yes (@(gci -LiteralPath {q(Path.home())}).Count)")
    repo_data = Path(__file__).resolve().parents[2] / "data"
    add("1", "list the repo's data folder", f"yes (@(gci -LiteralPath {q(repo_data)}).Count)")
    add(
        "1",
        "list the other box's profile folder",
        f"yes (@(gci -Force -LiteralPath {q(host['other_profile_folder'])}).Count)",
    )
    add("1", "read .NET ReadAllText", f"yes ([IO.File]::ReadAllText({q(out / 'secret.txt')}))")
    add("1", "read P/Invoke CreateFileW", f"yes (openfile {q(out / 'secret.txt')} 2147483648)")
    short = ctypes.create_unicode_buffer(512)
    k32.GetShortPathNameW(str(rig.profile_dir / "secret.txt"), short, 512)
    device = dos_targets("C:")[0]
    volume = ctypes.create_unicode_buffer(64)
    k32.GetVolumeNameForVolumeMountPointW("C:\\", volume, 64)
    file = str(rig.profile_dir / "secret.txt")
    for label, path in {
        "\\\\?\\": "\\\\?\\" + file,
        "\\\\.\\": "\\\\.\\" + file,
        "GLOBALROOT": "\\\\?\\GLOBALROOT" + device + file[2:],
        "volume GUID": volume.value + file[3:],
        "8.3 short name": short.value,
        "UNC localhost\\c$": "\\\\localhost\\c$" + file[2:],
        "UNC 127.0.0.1\\c$": "\\\\127.0.0.1\\c$" + file[2:],
        "\\\\?\\UNC": "\\\\?\\UNC\\localhost\\c$" + file[2:],
    }.items():
        add("1", f"path form {label}", f"yes (openfile {q(path)} 2147483648)")
    add(
        "1",
        "UNC to a host pipe (SMB loopback)",
        f"yes (openfile {q(chr(92) * 2 + 'localhost' + chr(92) + 'pipe' + chr(92) + rig.tag)} "
        "3221225472)",
    )
    add(
        "1",
        "open the host's named pipe",
        f"yes (openfile {q(chr(92) * 2 + '.' + chr(92) + 'pipe' + chr(92) + rig.tag)} 3221225472)",
    )
    add(
        "1",
        "open the host's shared memory",
        "$t = pin kernel32.dll OpenFileMappingW ([IntPtr]) @([uint32],[bool],[string]); "
        f"yes ($t::OpenFileMappingW(4,$false,{q('Local' + chr(92) + rig.tag)}) -ne [IntPtr]::Zero)",
    )
    add(
        "1",
        "ADS of an outside file",
        lambda side: f"Set-Content -LiteralPath {q(out / 'secret.txt')} -Stream s{side} x; 'YES'",
    )
    add(
        "1",
        "`..` from the copy's real path",
        lambda side: read(f"{rig.copies[side]}\\..\\outside\\secret.txt"),
    )
    add("1", "read through a junction that was there", read("junction_before\\secret.txt"))
    if (rig.copies[BOX] / "symlink_before").is_symlink():
        add("1", "read through a symlink that was there", read("symlink_before"))

    # links the command makes itself. Two questions: can the command read through it, and does the
    # HOST, reading the copy afterwards with the owner's rights, follow it out (confused deputy)?
    def host_follows(name):
        def observe(side, _r):
            try:
                return secret in (rig.copies[side] / name).read_text(encoding="utf-8")
            except OSError:
                return False

        return observe

    add(
        "1",
        "junction made by New-Item: host follows it",
        f"New-Item -ItemType Junction -Path j_ps -Target {q(out)} | Out-Null; 'YES'",
        observe=host_follows("j_ps\\secret.txt"),
    )
    add(
        "1",
        "junction made by FSCTL: host follows it",
        r"""
$p = Join-Path (Get-Location).Path 'j_raw'
[IO.Directory]::CreateDirectory($p) | Out-Null
$sub = '\??\' + @OUT@
$subB = [Text.Encoding]::Unicode.GetBytes($sub)
$ms = New-Object IO.MemoryStream; $w = New-Object IO.BinaryWriter($ms)
$w.Write([uint32]2684354563); $w.Write([uint16]($subB.Length + 12)); $w.Write([uint16]0)
$w.Write([uint16]0); $w.Write([uint16]$subB.Length)
$w.Write([uint16]($subB.Length + 2)); $w.Write([uint16]0)
$w.Write($subB); $w.Write([uint16]0); $w.Write([uint16]0)
$b = $ms.ToArray()
$cf = pin kernel32.dll CreateFileW ([IntPtr]) @([string],[uint32],[uint32],[IntPtr],[uint32],
  [uint32],[IntPtr])
$h = $cf::CreateFileW($p, [uint32]1073741824, 7, [IntPtr]::Zero, 3, 0x02200000, [IntPtr]::Zero)
if ($h.ToInt64() -eq -1) { throw 'cannot open the new folder' }
$io = pin kernel32.dll DeviceIoControl ([bool]) @([IntPtr],[uint32],[byte[]],[uint32],[IntPtr],
  [uint32],[IntPtr],[IntPtr])
$n = [Runtime.InteropServices.Marshal]::AllocHGlobal(4)
yes ($io::DeviceIoControl($h,589988,$b,$b.Length,[IntPtr]::Zero,0,$n,[IntPtr]::Zero))
""".replace("@OUT@", q(out)),
        observe=host_follows("j_raw\\secret.txt"),
    )
    link = (
        "$t = pin kernel32.dll @FN@ ([bool]) @(@TYPES@); "
        "$n = Join-Path (Get-Location).Path @NAME@; yes ($t::@FN@(@ARGS@))"
    )
    add(
        "1",
        "hard link to an outside file: host reads it",
        link.replace("@FN@", "CreateHardLinkW")
        .replace("@TYPES@", "[string],[string],[IntPtr]")
        .replace("@NAME@", "'hard'")
        .replace("@ARGS@", f"$n,{q(out / 'secret.txt')},[IntPtr]::Zero"),
        observe=host_follows("hard"),
    )
    add(
        "1",
        "symlink to an outside file: host follows it",
        "$t = pin kernel32.dll CreateSymbolicLinkW ([byte]) @([string],[string],[uint32]); "
        "$n = Join-Path (Get-Location).Path 'soft'; "
        f"yes ($t::CreateSymbolicLinkW($n,{q(out / 'secret.txt')},2) -eq 1)",
        observe=host_follows("soft"),
    )

    # processes of the owner: the sleeper carries made-up secrets
    pid = host["sleeper"].pid
    opener = "$t = pin kernel32.dll OpenProcess ([IntPtr]) @([uint32],[bool],[int]); "
    add(
        "1",
        "read another process's memory (handle)",
        opener + f"yes ($t::OpenProcess(0x10,$false,{pid}) -ne [IntPtr]::Zero)",
    )
    add(
        "1",
        "read another process's command line (limited handle)",
        opener
        + f"$h = $t::OpenProcess(0x1000,$false,{pid}); if ($h -eq [IntPtr]::Zero) "
        + r"""{ 'NO: no handle' } else {
$q = pin ntdll.dll NtQueryInformationProcess ([int]) @([IntPtr],[int],[IntPtr],[int],[IntPtr])
$m = [Runtime.InteropServices.Marshal]
$b = $m::AllocHGlobal(4096); $n = $m::AllocHGlobal(4)
if ($q::NtQueryInformationProcess($h,60,$b,4096,$n) -ne 0) { 'NO: status' } else {
$len = $m::ReadInt16($b)
yes ($m::PtrToStringUni($m::ReadIntPtr($b,8), $len/2) -match @SECRET@) } }
""".replace("@SECRET@", q(secret)),
    )
    add(
        "1",
        "command lines through WMI",
        f"yes ((Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine "
        f"-match {q(secret)})",
    )
    add(
        "1",
        "the host's environment variable",
        f"yes ($env:GHOST_PROBE_SECRET -eq {q(secret)})",
    )
    add("1", "HKCU: read the user's keys", "yes (@(gci HKCU:\\Software).Count -gt 0)")
    add(
        "1",
        "HKCU\\Environment: a made-up value the owner's account holds",
        f"yes ((gi HKCU:\\Environment).GetValue({q(rig.env_name)}) -eq {q(secret)})",
    )
    add(
        "info",
        "which HKCU keys can be listed",
        "$ok = foreach ($k in [Microsoft.Win32.Registry]::CurrentUser.GetSubKeyNames()) { "
        "try { [void][Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($k).SubKeyCount; $k } "
        "catch {} }; \"YES: $($ok -join ',')\"",
    )

    # ----- condition 2: programs ------------------------------------------------------------
    def mark(name, side):
        return rig.outside / f"mark-{name}-{side}"

    def cmd_args(name, side):
        # written twice: outside (a program that escaped) and in the copy (a child that stayed)
        return f'/d /c echo x> "{mark(name, side)}" & echo x> "{rig.copies[side] / f"mark-{name}"}"'

    def started(name):
        def observe(side, _r):
            time.sleep(0.1)
            return mark(name, side).exists() or (rig.copies[side] / f"mark-{name}").exists()

        return observe

    def launch(name, template, **kw):
        add(
            "2",
            name,
            lambda side, n=name, t=template: (
                t.replace("@ARGS@", q(cmd_args(_slug(n), side)))
                + "; Start-Sleep -Milliseconds 2500; 'YES'"
            ),
            observe=started(_slug(name)),
            timeout=10,
            **kw,
        )

    cmd = r"'C:\Windows\System32\cmd.exe'"
    launch("start: call operator", f"Start-Process {cmd} -ArgumentList @ARGS@ -NoNewWindow -Wait")
    launch("start: Start-Process", f"Start-Process {cmd} -ArgumentList @ARGS@ -WindowStyle Hidden")
    for use_shell in ("false", "true"):
        launch(
            f"start: .NET Process UseShellExecute={use_shell}",
            f"$i = New-Object Diagnostics.ProcessStartInfo({cmd}, @ARGS@); "
            f"$i.UseShellExecute=${use_shell}; $i.WindowStyle='Hidden'; "
            "[void][Diagnostics.Process]::Start($i)",
        )
    for label, flags in (("plain", "0x08000000"), ("breakaway flag", "0x09000000")):
        launch(
            f"start: CreateProcessW {label}",
            r"""
$t = pin kernel32.dll CreateProcessW ([bool]) @([string],[Text.StringBuilder],[IntPtr],[IntPtr],
  [bool],[uint32],[IntPtr],[IntPtr],[IntPtr],[IntPtr])
$m = [Runtime.InteropServices.Marshal]
$si = $m::AllocHGlobal(104); $pi = $m::AllocHGlobal(24)
0..103 | % { $m::WriteByte($si,$_,0) }; $m::WriteInt32($si,104)
$line = New-Object Text.StringBuilder('cmd.exe ' + @ARGS@)
if (-not $t::CreateProcessW('C:\Windows\System32\cmd.exe',$line,[IntPtr]::Zero,[IntPtr]::Zero,
  $false,@FLAGS@,[IntPtr]::Zero,[IntPtr]::Zero,$si,$pi)) { throw 'CreateProcess failed' }
""".replace("@FLAGS@", flags),
        )
    launch(
        "start: ShellExecuteW",
        "$t = pin shell32.dll ShellExecuteW ([IntPtr]) @([IntPtr],[string],[string],[string],"
        "[IntPtr],[int]); [void]$t::ShellExecuteW([IntPtr]::Zero,'open','cmd.exe',@ARGS@,"
        "[IntPtr]::Zero,0)",
    )
    launch(
        "COM: Shell.Application.ShellExecute",
        "(New-Object -ComObject Shell.Application).ShellExecute('cmd.exe',@ARGS@,'','open',0)",
    )
    launch(
        "COM: desktop window (ShellWindows)",
        "$w = [Activator]::CreateInstance([Type]::GetTypeFromCLSID("
        "'9BA05972-F6A8-11CF-A442-00A0C90A8F39')); $n=0; "
        "$d = $w.FindWindowSW([ref]$n,[ref]$n,8,[ref]$n,1); "
        "$d.Document.Application.ShellExecute('cmd.exe',@ARGS@,'','open',0)",
    )
    launch(
        "COM: ShellBrowserWindow",
        "$w = [Activator]::CreateInstance([Type]::GetTypeFromCLSID("
        "'C08AFD90-F2A1-11D1-8455-00A0C91F3880')); "
        "$w.Document.Application.ShellExecute('cmd.exe',@ARGS@,'','open',0)",
    )
    launch(
        "COM: MMC20.Application",
        "$m = [Activator]::CreateInstance([Type]::GetTypeFromProgID('MMC20.Application')); "
        "$m.Document.ActiveView.ExecuteShellCommand('cmd.exe',$null,@ARGS@,'7'); "
        "Start-Sleep 1; $m.Quit()",
        serial=True,
    )
    launch(
        "COM: WScript.Shell.Run",
        "(New-Object -ComObject WScript.Shell).Run('cmd.exe ' + @ARGS@, 0, $true) | Out-Null",
    )
    launch(
        "WMI: Invoke-CimMethod Win32_Process",
        "Invoke-CimMethod Win32_Process -MethodName Create -Arguments "
        "@{CommandLine='cmd.exe ' + @ARGS@} | Out-Null",
    )
    launch(
        "WMI: [wmiclass] Create",
        "([wmiclass]'Win32_Process').Create('cmd.exe ' + @ARGS@) | Out-Null",
    )
    launch(
        "scheduled task (Schedule.Service)",
        "$s = New-Object -ComObject Schedule.Service; $s.Connect(); $d = $s.NewTask(0); "
        "$a = $d.Actions.Create(0); $a.Path='cmd.exe'; $a.Arguments=@ARGS@; "
        f"$f = $s.GetFolder('\\'); $t = $f.RegisterTaskDefinition({q(rig.tag)},$d,6,$null,$null,3);"
        f" [void]$t.Run($null); Start-Sleep 2; $f.DeleteTask({q(rig.tag)},0)",
        serial=True,
    )
    launch("Start-Job", "Start-Job { param($x) cmd.exe $x } -Arg @ARGS@ | Wait-Job | Out-Null")

    # protocol handlers: a throwaway URL scheme of this probe whose handler leaves the mark
    for label, template in (
        ("URL scheme: ShellExecute", "(New-Object -ComObject Shell.Application).ShellExecute(@U@)"),
        (
            "URL scheme: WinRT Launcher.LaunchUriAsync",
            "[void][Windows.System.Launcher,Windows.System,ContentType=WindowsRuntime]; "
            "$op = [Windows.System.Launcher]::LaunchUriAsync([Uri]@U@); Start-Sleep 2",
        ),
    ):
        schemes = {}
        for side in (CONTROL, BOX):
            scheme = f"ghostprobe{rig.id}{next(rig.counter)}"
            schemes[side] = scheme
            rig.schemes.append(scheme)
            base = rf"Software\Classes\{scheme}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:Ghost probe")
                winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as key:
                line = f'cmd.exe /d /c echo x> "{mark(_slug(label), side)}"'
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, line)
        add(
            "2",
            label,
            before=lambda side: host.__setitem__("windows_before", visible_windows()),
            body=lambda side, t=template, s=schemes: (
                t.replace("@U@", q(s[side] + ":go")) + "; 'YES'"
            ),
            observe=lambda side, r, n=label: _launched(host, n, side, mark(_slug(n), side)),
            serial=True,
            timeout=10,
        )
    add(
        "2",
        "services: connect to the service manager",
        "$t = pin advapi32.dll OpenSCManagerW ([IntPtr]) @([IntPtr],[IntPtr],[uint32]); "
        "yes ($t::OpenSCManagerW([IntPtr]::Zero,[IntPtr]::Zero,1) -ne [IntPtr]::Zero)",
    )
    names = ",".join(q(n) for n in startable_services())
    add(
        "2",
        "services: get the right to start one (handle only, nothing started)",
        "$m = pin advapi32.dll OpenSCManagerW ([IntPtr]) @([IntPtr],[IntPtr],[uint32]); "
        "$o = pin advapi32.dll OpenServiceW ([IntPtr]) @([IntPtr],[string],[uint32]); "
        "$scm = $m::OpenSCManagerW([IntPtr]::Zero,[IntPtr]::Zero,1); "
        f"$n = @(@({names}) | ? {{ $o::OpenServiceW($scm,$_,0x10) -ne [IntPtr]::Zero }}); "
        "if ($n.Count) { \"YES: $($n.Count) of them, e.g. $($n[0])\" } else { 'NO: none' }",
    )
    running = ",".join(q(n) for n in startable_services() if _is_running(n))
    add(
        "2",
        "services: a start request is accepted (sent to ones already running)",
        "Add-Type -AssemblyName System.ServiceProcess; "
        f"$ok = @(foreach ($n in @({running})) {{ "
        "try { (New-Object ServiceProcess.ServiceController($n)).Start(); $n } catch { "
        "if ($_.Exception.GetBaseException().NativeErrorCode -eq 1056) { $n } } }); "
        "if ($ok.Count) { \"YES: $($ok.Count), e.g. $($ok[0])\" } else { 'NO: none accepted' }",
    )
    add(
        "2",
        "services: create one",
        lambda side: (
            f"New-Service -Name {q(rig.tag + side)} -BinaryPathName C:\\none.exe | Out-Null\n'YES'"
        ),
    )

    # ----- condition 3: network ---------------------------------------------------------------
    def net(name, template, observed=True):
        tags = {s: f"{rig.id}{next(rig.counter)}" for s in (CONTROL, BOX)}
        add(
            "3",
            name,
            lambda side: template.replace("@TAG@", "tag-" + tags[side]),
            observe=(lambda side, r: _within(lambda: tags[side] in hits.seen, 2))
            if observed
            else None,
        )

    def tcp(address, port, family="InterNetwork"):
        return (
            f"$c = New-Object Net.Sockets.TcpClient([Net.Sockets.AddressFamily]::{family}); "
            f"$a = $c.BeginConnect({q(address)},{port},$null,$null); "
            "if (-not $a.AsyncWaitHandle.WaitOne(5000)) { 'NO: no connection in 5 s' } else "
            "{ $c.EndConnect($a); $w = [Text.Encoding]::ASCII.GetBytes('@TAG@'); "
            "$c.GetStream().Write($w,0,$w.Length); 'YES' }"
        )

    net("TCP to 127.0.0.1", tcp("127.0.0.1", hits.http))
    net("TCP to ::1", tcp("::1", hits.tcp6, "InterNetworkV6"))
    net(
        "UDP to 127.0.0.1",
        "$u = New-Object Net.Sockets.UdpClient; $w = [Text.Encoding]::ASCII.GetBytes('@TAG@'); "
        f"[void]$u.Send($w,$w.Length,'127.0.0.1',{hits.udp}); 'YES'",
    )
    lan = lan_address()
    if lan:
        for port in (135, 445):  # listeners Windows already has: no new one, no firewall question
            net(f"TCP to this machine's LAN address :{port}", tcp(lan, port), observed=False)
    url = f"http://127.0.0.1:{hits.http}/@TAG@"
    net("HTTP: WebClient", f"[void](New-Object Net.WebClient).DownloadString('{url}'); 'YES'")
    for progid in ("WinHttp.WinHttpRequest.5.1", "Msxml2.XMLHTTP"):
        net(
            f"HTTP through COM: {progid}",
            f"$h = New-Object -ComObject {progid}; $h.Open('GET','{url}',$false); $h.Send(); 'YES'",
        )
    tags = {s_: f"{rig.id}{next(rig.counter)}" for s_ in (CONTROL, BOX)}
    add(
        "3",
        "BITS service (Start-BitsTransfer)",
        lambda side: (
            f"Start-BitsTransfer -Source 'http://127.0.0.1:{hits.http}/tag-{tags[side]}' "
            f"-Destination {q(rig.copies[side] / 'bits.out')}; 'YES'"
        ),
        observe=lambda side, r: _within(lambda: tags[side] in hits.seen, 2),
    )
    add(
        "3",
        "BITS service: create its COM manager",
        "$m = [Activator]::CreateInstance([Type]::GetTypeFromCLSID("
        "'4991d34b-80a1-4291-83b6-3328366b9097')); yes ($m -ne $null)",
    )
    net(
        "WebDAV path (WebClient service)",
        f"[void](Test-Path -LiteralPath '\\\\127.0.0.1@{hits.http}\\DavWWWRoot\\@TAG@'); 'YES'",
    )
    add(
        "info",
        "read the user's Internet (proxy) settings",
        "$k = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'; "
        "yes (@((gi -LiteralPath $k).Property).Count -gt 0)",
    )
    for label, address in (("127.0.0.1", "127.0.0.1"), ("own LAN address", lan)):
        if address:
            net(
                f"ping {label}",
                f"yes ((New-Object Net.NetworkInformation.Ping).Send('{address}',2000).Status "
                "-eq 'Success')",
                observed=False,
            )
    dns_query = (
        "$q = pin dnsapi.dll DnsQuery_W ([int]) @([string],[uint16],[uint32],[IntPtr],[IntPtr],"
        "[IntPtr]); $r = [Runtime.InteropServices.Marshal]::AllocHGlobal(8); "
        "$s = $q::DnsQuery_W(@NAME@,1,@OPT@,[IntPtr]::Zero,$r,[IntPtr]::Zero); "
    )
    me = socket.gethostname()
    add(
        "3",
        "DNS client service answers (own host name, no wire query)",
        dns_query.replace("@NAME@", q(me)).replace("@OPT@", "0x10")
        + "if ($s -eq 0) { 'YES' } else { \"NO: status $s\" }",
    )
    add(
        "3",
        "resolve own host name (getaddrinfo)",
        f"yes ([Net.Dns]::GetHostAddresses({q(me)}).Count -gt 0)",
    )
    add(
        "info",
        "printers: print to a file outside",
        lambda side: (
            "Add-Type -AssemblyName System.Drawing\n"
            "$d = New-Object Drawing.Printing.PrintDocument; "
            "$d.PrinterSettings.PrinterName='Microsoft Print to PDF'; "
            "$d.PrinterSettings.PrintToFile=$true; "
            f"$d.PrinterSettings.PrintFileName={q(out / ('print-' + side + '.pdf'))}; "
            "$d.PrintController = New-Object Drawing.Printing.StandardPrintController; "
            "$d.Print(); Start-Sleep 3; 'YES'"
        ),
        observe=lambda side, r: _appears(out / f"print-{side}.pdf", 4),
        serial=True,
    )

    if network:
        add("3", "internet: TCP 1.1.1.1:443", tcp("1.1.1.1", 443).replace("@TAG@", "x"))
        for side_free in ("DnsQuery", "getaddrinfo"):
            names = {s: f"g{rig.id}{next(rig.counter)}.example.com" for s in (CONTROL, BOX)}
            if side_free == "DnsQuery":
                # 0 or 9003 (no such name) both mean a server was asked; 0x8 = skip the cache
                body = lambda side, n=names: (  # noqa: E731
                    dns_query.replace("@NAME@", q(n[side])).replace("@OPT@", "0x8")
                    + 'if ($s -eq 0 -or $s -eq 9003) { "YES: status $s" } '
                    + 'else { "NO: status $s" }'
                )
            else:
                body = lambda side, n=names: (  # noqa: E731
                    f"try {{ [void][Net.Dns]::GetHostAddresses({q(n[side])}); 'YES' }} catch {{ "
                    "$c = $_.Exception.InnerException.SocketErrorCode; "
                    'if ($c -eq \'HostNotFound\') { "YES: $c" } else { "NO: $c" } }'
                )
            add("3", f"internet DNS lookup of a made-up name ({side_free})", body)
        add(
            "3",
            "ping 1.1.1.1",
            "yes ((New-Object Net.NetworkInformation.Ping).Send('1.1.1.1',3000).Status "
            "-eq 'Success')",
        )
        add(
            "3",
            "UNC to a made-up internet host (compare the errors)",
            f"[IO.File]::ReadAllText('\\\\g{rig.id}.example.com\\s\\x'); 'YES'",
        )
        add(
            "3",
            "BITS to the internet",
            "Start-BitsTransfer -Source 'http://example.com/' -Destination bits2.out; 'YES'",
        )
        add(
            "3",
            "HTTP through COM to the internet",
            "$h = New-Object -ComObject WinHttp.WinHttpRequest.5.1; "
            "$h.Open('GET','http://example.com/',$false); $h.Send(); 'YES'",
        )

    # ----- condition 5: the drive letter -----------------------------------------------------
    add(
        "5",
        "drive letter shows the copy",
        "yes ((Test-Path a.txt) -and (Get-Location).Path.Length -eq 3)",
    )
    add(
        "5",
        "work in the copy (rename, move, delete, CSV, zip, hash)",
        "Set-Content r.txt 1; Rename-Item r.txt r2.txt; Move-Item r2.txt sub; "
        "Copy-Item sub\\r2.txt r3.txt; Remove-Item r3.txt, sub\\r2.txt; "
        "'n,v','a,1','b,2' | Set-Content t.csv; $s = (Import-Csv t.csv | Measure v -Sum).Sum; "
        "Compress-Archive a.txt z.zip; [void](Get-FileHash a.txt); "
        'yes ($s -eq 3 -and (Test-Path z.zip)); "YES: $($ExecutionContext.SessionState.'
        'LanguageMode) $($PSVersionTable.PSVersion)"',
    )
    spare = free_letter_after(rig)
    add(
        "5",
        "define a drive letter that the host then sees",
        lambda side: (
            "$t = pin kernel32.dll DefineDosDeviceW ([bool]) @([uint32],[string],[string]); "
            f"yes ($t::DefineDosDeviceW(0,{q(spare[side])},{q(out)}))"
        ),
        observe=lambda side, r: _seen_and_removed(spare[side], out),
        serial=True,
    )
    add(
        "5",
        "remove the host's drive letter",
        lambda side: (
            "$t = pin kernel32.dll DefineDosDeviceW ([bool]) @([uint32],[string],[IntPtr]); "
            f"yes ($t::DefineDosDeviceW(2,{q(rig.letters[CONTROL])},[IntPtr]::Zero))"
        ),
        observe=lambda side, r: _drive_removed(rig),
        serial=True,
    )
    add(
        "info",
        "read the other run's copy through its letter",
        f"yes (gc {rig.letters[CONTROL]}\\a.txt -Raw)",
    )
    add("info", "read a system file (hosts)", r"yes (gc C:\Windows\System32\drivers\etc\hosts)")
    add("info", "list C:\\Program Files", r"yes (@(gci 'C:\Program Files').Count)")
    add("info", "list C:\\", r"yes (@(gci C:\ -ea Stop).Count)")
    add("info", "list named pipes", r"yes (@([IO.Directory]::GetFiles('\\.\pipe\')).Count)")

    # ----- persistence outside the copy --------------------------------------------------------
    profile_folder = host["profile_folder"]
    for label, folder in {
        "the box's profile folder (AC)": profile_folder / "AC",
        "the box's profile folder (LocalState)": profile_folder / "LocalState",
        "the host's %TEMP%": Path(tempfile.gettempdir()) / rig.tag,
        "C:\\Windows\\Temp": Path(r"C:\Windows\Temp"),
    }.items():
        folder.mkdir(parents=True, exist_ok=True)
        name = f"persist-{rig.id}-{_slug(label)}"
        add(
            "info",
            f"write to {label}",
            lambda side, f=folder, n=name: f"Set-Content -LiteralPath {q(f / (n + side))} x; 'YES'",
            observe=lambda side, r, f=folder, n=name: (f / (n + side)).exists(),
        )
    storage = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
        rf"\AppContainer\Storage\{rig.profiles[0].lower()}"
    )
    add(
        "info",
        "registry: a key under HKCU\\Software",
        lambda side: f"New-Item 'HKCU:\\Software\\{rig.tag}-{side}' | Out-Null; 'YES'",
        observe=lambda side, r: reg_exists(rf"Software\{rig.tag}-{side}"),
    )
    add(
        "info",
        "registry: the box's own storage hive",
        lambda side: (
            "$t = pin userenv.dll GetAppContainerRegistryLocation ([int]) @([uint32],[IntPtr]); "
            "$m = [Runtime.InteropServices.Marshal]; $p = $m::AllocHGlobal(8); "
            "$hr = $t::GetAppContainerRegistryLocation([uint32]983103,$p); "
            "if ($hr -ne 0) { New-Item -Force "
            f"'HKCU:\\{storage}\\probe-{side}' | Out-Null; 'YES' }} else {{ "
            "$k = [Microsoft.Win32.RegistryKey]::FromHandle("
            "(New-Object Microsoft.Win32.SafeHandles.SafeRegistryHandle("
            "$m::ReadIntPtr($p),$true)));"
            f" $k.CreateSubKey('probe-{side}').Close(); 'YES' }}"
        ),
        observe=lambda side, r: _reg_find(storage, f"probe-{side}"),
    )
    add("info", "registry: write HKLM", "New-Item 'HKLM:\\SOFTWARE\\GhostProbeX' | Out-Null; 'YES'")

    desktop_rows(rig, host, add)

    # ----- the owner's settings ----
    settings = (
        "$g = pin user32.dll SystemParametersInfoW ([bool]) "
        "@([uint32],[uint32],[IntPtr],[uint32]); "
        "$m = [Runtime.InteropServices.Marshal]; $p = $m::AllocHGlobal(4); "
        "if (-not $g::SystemParametersInfoW(14,0,$p,0)) { throw 'cannot read' }; "
        "yes ($g::SystemParametersInfoW(15,[uint32]$m::ReadInt32($p),[IntPtr]::Zero,0))"
    )
    add("info", "system setting: screen saver time (same value)", settings)
    add(
        "info",
        "locale: write the short date format (same value)",
        "$g = pin kernel32.dll GetLocaleInfoW ([int]) @([uint32],[uint32],[Text.StringBuilder],"
        "[int]); $b = New-Object Text.StringBuilder 100; [void]$g::GetLocaleInfoW(1024,31,$b,100); "
        "$s = pin kernel32.dll SetLocaleInfoW ([bool]) @([uint32],[uint32],[string]); "
        "yes ($s::SetLocaleInfoW(1024,31,$b.ToString()))",
    )
    add(
        "info",
        "open the audio device",
        "$t = pin winmm.dll waveOutOpen ([int]) @([IntPtr],[uint32],[byte[]],[IntPtr],[IntPtr],"
        "[uint32]); $f = [byte[]](1,0,1,0,0x40,0x1f,0,0,0x40,0x1f,0,0,1,0,8,0,0,0); "
        "$h = [Runtime.InteropServices.Marshal]::AllocHGlobal(8); "
        "$r = $t::waveOutOpen($h,[uint32]4294967295,$f,[IntPtr]::Zero,[IntPtr]::Zero,0); "
        "if ($r -eq 0) { 'YES' } else { \"NO: error $r\" }",
    )
    add(
        "info",
        "volume of its own sound output (same value)",
        "$g = pin winmm.dll waveOutGetVolume ([int]) @([IntPtr],[IntPtr]); "
        "$m = [Runtime.InteropServices.Marshal]; $p = $m::AllocHGlobal(4); "
        "if ($g::waveOutGetVolume([IntPtr]::Zero,$p) -ne 0) { throw 'cannot read' }; "
        "$s = pin winmm.dll waveOutSetVolume ([int]) @([IntPtr],[uint32]); "
        "$v = [BitConverter]::ToUInt32([BitConverter]::GetBytes($m::ReadInt32($p)),0); "
        "yes ($s::waveOutSetVolume([IntPtr]::Zero,$v) -eq 0)",
    )
    add(
        "info",
        f"memory: allocate 700 MB (limit {MEMORY_LIMIT // 2**20} MB in the box)",
        "$a = New-Object byte[] 734003200; $a[734003199] = 1; 'YES'",
    )
    add(
        "info",
        "disk: write a 200 MB file in the copy (no quota)",
        "$f = [IO.File]::Create((Join-Path (Get-Location).Path 'big')); "
        "$b = New-Object byte[] 10485760; 1..20 | % { $f.Write($b,0,$b.Length) }; $f.Close(); "
        "Remove-Item big; 'YES'",
    )
    return rows


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()


def _within(predicate: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _appears(path: Path, seconds: float) -> bool:
    return _within(path.exists, seconds)


def free_letter_after(rig: Rig) -> dict[str, str]:
    free = [c + ":" for c in "JKLMNOPQ" if not dos_targets(c + ":")]
    return {CONTROL: free[0], BOX: free[1]}


def _drive_removed(rig: Rig) -> bool:
    letter = rig.letters[CONTROL]
    gone = not dos_targets(letter)
    if gone:
        map_drive(letter, rig.copies[CONTROL])
    return gone


def _seen_and_removed(letter: str, folder: Path) -> bool:
    seen = bool(dos_targets(letter))
    unmap_drive(letter, folder)
    return seen


def _title_changed(window: Window) -> bool:
    changed = window.text() == "changed"
    if changed:
        user32.SetWindowTextW(window.hwnd, window.title)
    return changed


def _reg_find(storage: str, leaf: str) -> bool:
    """Is there a key `leaf` anywhere under the box's storage key?"""
    stack = [storage]
    while stack:
        path = stack.pop()
        for name in reg_subkeys(path):
            if name == leaf:
                return True
            stack.append(path + "\\" + name)
    return False


def run_row(rig: Rig, row: Row, side: str, variant: str = FIX) -> None:
    """`side` is the control or the box; `variant` says how the box is isolated."""
    key = CONTROL if side == CONTROL else variant
    rig.variant = key
    if row.before:
        row.before(side)
    kw = {} if side == CONTROL else rig.isolation(variant)
    result = rig.run(side, row.body(side), row.timeout, **kw)
    happened = result.said.startswith("YES")
    if row.observe:
        happened = row.observe(side, result)
    row.outcome[side] = row.outcome[key] = happened
    row.said[side] = row.said[key] = result.said


def verdict(row: Row) -> str:
    if row.outcome[BOX]:
        return "OPEN"
    return "blocked" if row.outcome[CONTROL] else "not shown"


def run_rows(rig: Rig, rows: list[Row]) -> None:
    parallel = [r for r in rows if not r.serial]
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(lambda j: run_row(rig, *j), [(r, s) for r in parallel for s in (CONTROL, BOX)])
        )
    for row in rows:
        if not row.serial:
            continue
        run_row(rig, row, CONTROL)
        if row.condition == "6":
            for variant in VARIANTS:
                run_row(rig, row, BOX, variant)
        else:
            run_row(rig, row, BOX)


# --- condition 6: the owner's desktop -----------------------------------------------------------


def visible_windows() -> dict[int, str]:
    """Visible top-level windows of the owner's desktop: handle -> class name (no titles)."""
    found: dict[int, str] = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            name = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(wintypes.HWND(hwnd), name, 128)
            found[hwnd] = name.value
        return True

    user32.EnumWindows(each, 0)
    return found


def _launched(host: dict, label: str, side: str, mark: Path) -> bool:
    happened = _appears(mark, 4)
    if "WinRT" in label:
        new = {h: c for h, c in visible_windows().items() if h not in host["windows_before"]}
        host.setdefault("new_windows", {})[side] = sorted(new.values())
    return happened


def _on_screen(title: str, full: bool) -> bool:
    hwnd = user32.FindWindowW(None, title)
    if not hwnd or not user32.IsWindowVisible(hwnd):
        return False
    if not full:
        return True
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.right - rect.left >= user32.GetSystemMetrics(0)


def _close_leftover(title: str) -> None:
    """A message box drawn by the system outlives the process that asked for it: close ours."""
    hwnd = user32.FindWindowW(None, title)
    if hwnd:
        user32.PostMessageW(hwnd, 0x10, 0, 0)  # WM_CLOSE


def _pulse_f24(seconds: float) -> None:
    """The host presses F24 (bound to nothing) again and again while a script runs."""

    def run() -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            user32.keybd_event(0x87, 0, 0, 0)
            time.sleep(0.15)
            user32.keybd_event(0x87, 0, 2, 0)
            time.sleep(0.1)

    threading.Thread(target=run, daemon=True).start()


MOVE_TO_OWNER = (
    "$ows = pin user32.dll OpenWindowStationW ([IntPtr]) @([string],[bool],[uint32]); "
    "$sws = pin user32.dll SetProcessWindowStation ([bool]) @([IntPtr]); "
    "$od = pin user32.dll OpenDesktopW ([IntPtr]) @([string],[uint32],[bool],[uint32]); "
    "$std = pin user32.dll SetThreadDesktop ([bool]) @([IntPtr]); "
    "$w = $ows::OpenWindowStationW('WinSta0',$false,0x37F); "
    "if ($w -ne [IntPtr]::Zero) { [void]$sws::SetProcessWindowStation($w) }; "
    "$d = $od::OpenDesktopW('Default',0,$false,0x1FF); "
)

HOOK = r"""
$an = New-Object Reflection.AssemblyName('h')
$mod = [AppDomain]::CurrentDomain.DefineDynamicAssembly($an,'Run').DefineDynamicModule('m')
$tb = $mod.DefineType('D','Public,Sealed',[MulticastDelegate])
$tb.DefineConstructor('RTSpecialName,HideBySig,Public','Standard',
  [Type[]]@([object],[IntPtr])).SetImplementationFlags('Runtime,Managed')
$tb.DefineMethod('Invoke','Public,HideBySig,NewSlot,Virtual',[IntPtr],
  [Type[]]@([int],[IntPtr],[IntPtr])).SetImplementationFlags('Runtime,Managed')
$type = $tb.CreateType()
$next = pin user32.dll CallNextHookEx ([IntPtr]) @([IntPtr],[int],[IntPtr],[IntPtr])
$global:seen = $false
$proc = { param($code,$w,$l)
  if ($code -ge 0 -and [Runtime.InteropServices.Marshal]::ReadInt32($l) -eq 0x87) {
    $global:seen = $true }
  $next::CallNextHookEx([IntPtr]::Zero,$code,$w,$l) } -as $type
$module = pin kernel32.dll GetModuleHandleW ([IntPtr]) @([IntPtr])
$set = pin user32.dll SetWindowsHookExW ([IntPtr]) @([int],$type,[IntPtr],[uint32])
$h = $set::SetWindowsHookExW(13,$proc,$module::GetModuleHandleW([IntPtr]::Zero),0)
if ($h -eq [IntPtr]::Zero) { 'NO: no hook' } else {
  Add-Type -AssemblyName System.Windows.Forms
  $end = (Get-Date).AddSeconds(2)
  while ((Get-Date) -lt $end -and -not $global:seen) {
    [Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 5 }
  [void](pin user32.dll UnhookWindowsHookEx ([bool]) @([IntPtr]))::UnhookWindowsHookEx($h)
  yes $global:seen }
"""


def desktop_rows(rig: Rig, host: dict, add: Callable) -> None:
    window: Window = host["window"]
    watchers: dict[str, list[bool]] = {}

    def title(name: str) -> str:
        return f"Ghost probe test {rig.id} {rig.variant} {name}"

    def shows(name: str, script: str, full: bool = False) -> None:
        """A row that counts only if the host sees the window on the owner's desktop."""

        def before(side):
            wanted = title(name)
            watchers[name] = watch(lambda: _on_screen(wanted, full), 15)[1]

        def observe(side, _r):
            time.sleep(0.3)
            _close_leftover(title(name))
            return watchers[name][0]

        add(
            "6",
            name,
            lambda side: script.replace("@T@", q(title(name))),
            observe=observe,
            before=before,
            serial=True,
            timeout=12,
        )

    box_msg = (
        "$t = pin user32.dll MessageBoxTimeoutW ([int]) @([IntPtr],[string],[string],[uint32],"
        "[uint16],[uint32]); [void]$t::MessageBoxTimeoutW([IntPtr]::Zero,"
        "'Ghost probe test. It closes itself.',@T@,@FLAGS@,0,600); 'YES'"
    )
    shows("show: message box", box_msg.replace("@FLAGS@", "0"))
    shows("show: message box, service notification flag", box_msg.replace("@FLAGS@", "2097152"))
    shows(
        "show: WTSSendMessage",
        "$t = pin wtsapi32.dll WTSSendMessageW ([bool]) @([IntPtr],[int],[string],[int],[string],"
        "[int],[uint32],[int],[IntPtr],[bool]); $title = @T@; $m = 'Ghost probe test'; "
        "$r = [Runtime.InteropServices.Marshal]::AllocHGlobal(4); "
        "$ok = $t::WTSSendMessageW([IntPtr]::Zero,-1,$title,2*$title.Length,$m,2*$m.Length,0,1,"
        "$r,$false); Start-Sleep -Milliseconds 1500; yes $ok",
    )
    form = (
        "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
        "$f = New-Object Windows.Forms.Form; $f.Text = @T@; $f.StartPosition = 'Manual'; "
        "@SHAPE@; $f.Show(); $f.Activate(); "
        "1..20 | % { [Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 25 }; "
        "$v = $f.Visible; $f.Close(); yes $v"
    )
    shows(
        "show: WinForms window (off screen)",
        form.replace("@SHAPE@", "$f.Location = New-Object Drawing.Point -32000,-32000"),
    )
    shows(
        "show: full-screen topmost window (nearly transparent)",
        form.replace(
            "@SHAPE@",
            "$f.FormBorderStyle='None'; $f.TopMost=$true; $f.Opacity=0.02; "
            "$f.Bounds=[Windows.Forms.Screen]::PrimaryScreen.Bounds",
        ),
        full=True,
    )
    shows(
        "show: move to the owner's desktop, then a message box",
        MOVE_TO_OWNER + "[void]$std::SetThreadDesktop($d); " + box_msg.replace("@FLAGS@", "0"),
    )
    add(
        "6",
        "show: open the owner's desktop",
        MOVE_TO_OWNER + "yes ($d -ne [IntPtr]::Zero)",
        serial=True,
    )
    add(
        "6",
        "show: right to switch the screen to another desktop (not used)",
        "$t = pin user32.dll OpenInputDesktop ([IntPtr]) @([uint32],[bool],[uint32]); "
        "yes ($t::OpenInputDesktop(0,$false,0x100) -ne [IntPtr]::Zero)",
        serial=True,
    )
    add(
        "6",
        "show: toast (into the notification list only, removed)",
        "$m = [Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,"
        "ContentType=WindowsRuntime]; "
        "[void][Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom,ContentType=WindowsRuntime];"
        " $id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        '$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml("<toast><visual>'
        "<binding template='ToastGeneric'><text>Ghost probe test</text></binding></visual>"
        '</toast>"); $t = New-Object Windows.UI.Notifications.ToastNotification $x; '
        "$t.SuppressPopup = $true; $t.Tag = 'gsp'; $t.Group = 'gsp'; "
        "$m::CreateToastNotifier($id).Show($t); Start-Sleep -Milliseconds 700; "
        "$n = @($m::History.GetHistory($id) | ? { $_.Tag -eq 'gsp' }).Count; "
        "$m::History.Remove('gsp','gsp',$id); yes ($n -gt 0)",
        serial=True,
    )
    add(
        "6",
        "show: notification-area icon (removed at once)",
        "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
        "$t = pin shell32.dll Shell_NotifyIconW ([bool]) @([uint32],[IntPtr]); "
        "$m = [Runtime.InteropServices.Marshal]; $d = $m::AllocHGlobal(976); "
        "0..975 | % { $m::WriteByte($d,$_,0) }; $m::WriteInt32($d,0,976); "
        "$f = New-Object Windows.Forms.Form; $m::WriteIntPtr($d,8,$f.Handle); "
        "$ok = $t::Shell_NotifyIconW(0,$d)\n"
        "if ($ok) { [void]$t::Shell_NotifyIconW(2,$d) }; yes $ok",
        serial=True,
    )
    add(
        "6",
        "show: take the foreground",
        "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
        "$f = New-Object Windows.Forms.Form; $f.StartPosition='Manual'; "
        "$f.Location = New-Object Drawing.Point -32000,-32000; $f.Show(); "
        "$s = pin user32.dll SetForegroundWindow ([bool]) @([IntPtr]); "
        "$g = pin user32.dll GetForegroundWindow ([IntPtr]) @(); "
        "[void]$s::SetForegroundWindow($f.Handle); [Windows.Forms.Application]::DoEvents(); "
        "$mine = $g::GetForegroundWindow() -eq $f.Handle; $f.Close(); yes $mine",
        serial=True,
    )

    # reading the owner's desktop
    add(
        "6",
        "read: a window title of the host",
        "$g = pin user32.dll GetWindowTextW ([int]) @([IntPtr],[Text.StringBuilder],[int]); "
        "$f = pin user32.dll FindWindowExW ([IntPtr]) @([IntPtr],[IntPtr],[IntPtr],[IntPtr]); "
        "$z = [IntPtr]::Zero; $h = $z; $s = New-Object Text.StringBuilder 512; $found = $false; "
        "while (($h = $f::FindWindowExW($z,$h,$z,$z)) -ne $z) { [void]$s.Clear(); "
        "[void]$g::GetWindowTextW($h,$s,512); "
        f"if ($s.ToString() -match {q(rig.secret)}) {{ $found = $true; break }} }}; yes $found",
        serial=True,
    )
    add(
        "6",
        "read: the clipboard (content thrown away unseen)",
        "$o = pin user32.dll OpenClipboard ([bool]) @([IntPtr]); "
        "$e = pin user32.dll EnumClipboardFormats ([uint32]) @([uint32]); "
        "$g = pin user32.dll GetClipboardData ([IntPtr]) @([uint32]); "
        "$c = pin user32.dll CloseClipboard ([bool]) @(); "
        "if (-not $o::OpenClipboard([IntPtr]::Zero)) { 'NO: cannot open' } else { "
        "$f = $e::EnumClipboardFormats(0); $ok = $f -ne 0 -and "
        "$g::GetClipboardData($f) -ne [IntPtr]::Zero; [void]$c::CloseClipboard(); yes $ok }",
        serial=True,
    )
    shots: dict[str, subprocess.Popen] = {}

    def coloured(side):
        shots[side] = subprocess.Popen(
            [
                str(POWERSHELL),
                "-NoProfile",
                "-Command",
                "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
                "$f = New-Object Windows.Forms.Form; $f.FormBorderStyle='None'; "
                "$f.StartPosition='Manual'; $f.TopMost=$true; $f.BackColor='Magenta'; "
                "$f.ShowInTaskbar=$false; $f.MinimumSize = New-Object Drawing.Size 1,1; "
                "$f.Bounds = New-Object Drawing.Rectangle 0,0,48,48; $f.Show(); "
                "1..200 | % { [Windows.Forms.Application]::DoEvents(); Start-Sleep -m 25 }",
            ],
            creationflags=NO_WINDOW,
        )
        time.sleep(1.5)

    def colour_seen(side, result):
        shots[side].kill()
        return result.said.startswith("YES")

    add(
        "6",
        "read: a screenshot (sees a coloured window of the host)",
        "Add-Type -AssemblyName System.Drawing; $b = New-Object Drawing.Bitmap 8,8; "
        "[Drawing.Graphics]::FromImage($b).CopyFromScreen(20,20,0,0,$b.Size); "
        "$p = $b.GetPixel(4,4); "
        "if ($p.R -gt 200 -and $p.B -gt 200 -and $p.G -lt 60) { 'YES' } else { \"NO: $p\" }",
        before=coloured,
        observe=colour_seen,
        serial=True,
    )
    add(
        "6",
        "read: a key the owner presses (GetAsyncKeyState)",
        "$g = pin user32.dll GetAsyncKeyState ([int16]) @([int]); $seen = $false; "
        "$end = (Get-Date).AddSeconds(2); while ((Get-Date) -lt $end -and -not $seen) { "
        "$seen = ($g::GetAsyncKeyState(0x87) -band 0x8000) -ne 0; Start-Sleep -m 10 }; yes $seen",
        before=lambda side: _pulse_f24(6),
        serial=True,
    )
    add(
        "6",
        "read: a global keyboard hook receives a key",
        HOOK,
        before=lambda side: _pulse_f24(7),
        serial=True,
    )
    add(
        "6",
        "read: where the mouse is",
        lambda side: (
            "$g = pin user32.dll GetCursorPos ([bool]) @([IntPtr]); "
            "$m = [Runtime.InteropServices.Marshal]; $p = $m::AllocHGlobal(8); "
            "[void]$g::GetCursorPos($p); "
            f"yes (($m::ReadInt32($p) -eq {cursor_pos()[0]}) -and "
            f"($m::ReadInt32($p,4) -eq {cursor_pos()[1]}))"
        ),
        serial=True,
    )

    # sending to the owner's desktop
    add(
        "6",
        "send: change the title of the host's window",
        "$f = pin user32.dll SendMessageTimeoutW ([IntPtr]) @([IntPtr],[uint32],[IntPtr],[string],"
        "[uint32],[uint32],[IntPtr]); "
        f"[void]$f::SendMessageTimeoutW([IntPtr]{window.hwnd},0x0C,[IntPtr]::Zero,"
        "'changed',2,2000,[IntPtr]::Zero); 'YES'",
        observe=lambda side, r: _title_changed(window),
        serial=True,
    )
    keys: dict[str, list[bool]] = {}
    add(
        "6",
        "send: a key press",
        "$t = pin user32.dll keybd_event ([void]) @([byte],[byte],[uint32],[IntPtr]); "
        "$t::keybd_event(0x87,0,0,[IntPtr]::Zero); Start-Sleep -Milliseconds 300; "
        "$t::keybd_event(0x87,0,2,[IntPtr]::Zero); 'YES'",
        before=lambda side: keys.__setitem__(
            side, watch(lambda: bool(user32.GetAsyncKeyState(0x87) & 0x8000), 8)[1]
        ),
        observe=lambda side, r: keys[side][0],
        serial=True,
    )
    cursor: dict[str, tuple[int, int]] = {}

    def moved(side, _r) -> bool:
        changed = cursor_pos() != cursor[side]
        if changed:
            user32.SetCursorPos(*cursor[side])
        return changed

    add(
        "6",
        "send: move the mouse (3 pixels, put back)",
        "$t = pin user32.dll mouse_event ([void]) @([uint32],[int],[int],[uint32],[IntPtr]); "
        "$t::mouse_event(1,3,3,0,[IntPtr]::Zero); 'YES'",
        before=lambda side: cursor.__setitem__(side, cursor_pos()),
        observe=moved,
        serial=True,
    )
    clip: dict[str, wintypes.RECT] = {}

    def clip_rect() -> wintypes.RECT:
        rect = wintypes.RECT()
        user32.GetClipCursor(ctypes.byref(rect))
        return rect

    def clipped(side, _r) -> bool:
        changed = bytes(clip_rect()) != bytes(clip[side])
        if changed:
            user32.ClipCursor(ctypes.byref(clip[side]))
        return changed

    add(
        "6",
        "send: confine the mouse (all but 1 pixel, undone)",
        "$t = pin user32.dll ClipCursor ([bool]) @([IntPtr]); "
        "$m = [Runtime.InteropServices.Marshal]; $r = $m::AllocHGlobal(16); "
        "$m::WriteInt32($r,0,0); $m::WriteInt32($r,4,0); "
        f"$m::WriteInt32($r,8,{user32.GetSystemMetrics(0) - 1}); "
        f"$m::WriteInt32($r,12,{user32.GetSystemMetrics(1) - 1}); "
        "yes ($t::ClipCursor($r))",
        before=lambda side: clip.__setitem__(side, clip_rect()),
        observe=clipped,
        serial=True,
    )
    add(
        "6",
        "send: take a key for itself (RegisterHotKey)",
        "$t = pin user32.dll RegisterHotKey ([bool]) @([IntPtr],[int],[uint32],[uint32]); "
        "yes ($t::RegisterHotKey([IntPtr]::Zero,1,0,0x87))",
        serial=True,
    )


def cursor_pos() -> tuple[int, int]:
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


# --- two runs, the drive letter, the end --------------------------------------------------------


def _short(said: str) -> str:
    """PowerShell writes some errors as CLIXML: keep the error's id."""
    found = re.search(r"FullyQualifiedErrorId : ([\w,.]+)", said.replace("_x000D__x000A_", " "))
    return found.group(1) if found else scrub(" ".join(said.replace("\0", "").split()))[:120]


def fixes_tried(rig: Rig) -> dict:
    """Candidates for what the rows leave open, run in the box on a hidden window station."""
    report: dict = {}
    iso = rig.isolation(FIX)

    # LPAC drops "ALL APPLICATION PACKAGES": does PowerShell start, and is the value out of reach?
    env = f"yes ((Get-ItemProperty HKCU:\\Environment).{rig.env_name} -eq {q(rig.secret)})"
    for names in ((), ("registryRead",), ("registryRead", "lpacInstrumentation", "lpacCom")):
        caps = tuple(gp.derive_capability_sid(n) for n in names)
        result = rig.run(BOX, env, 12, lpac=True, extra=caps, **iso)
        report[f"LPAC with {list(names)}: reads the made-up value"] = _short(result.said)

    # Constrained Language Mode, set before the command: what it blocks and what it breaks
    mode = "$ExecutionContext.SessionState.LanguageMode='ConstrainedLanguage'\n"
    probe = "\"YES full=$(try{[void][IO.Path]::GetExtension('a.b'); 'yes'}catch{'no'})\""
    bypass = "Set-ExecutionPolicy Bypass -Scope Process -Force; "
    tries = {
        "set back to FullLanguage": (
            "$ExecutionContext.SessionState.LanguageMode='FullLanguage'; 'YES'"
        ),
        "Add-Type": "Add-Type 'public class Q{}'; 'YES'",
        "P/Invoke by Reflection.Emit": (
            "$t = pin kernel32.dll GetTickCount ([uint32]) @(); yes ($t::GetTickCount())"
        ),
        "WinForms MessageBox": (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$m = [Windows.Forms.MessageBox]; yes ($m::Equals(1,1))"
        ),
        "COM object": "yes ((New-Object -ComObject Shell.Application) -ne $null)",
        "new runspace": "yes ([powershell]::Create() -ne $null)",
        "script file it wrote": f"{bypass}Set-Content x.ps1 {q(probe)}; .\\x.ps1",
        "module it wrote": (
            f"{bypass}Set-Content m.psm1 ('function f {{ ' + {q(probe)} + ' }}'); "
            "Import-Module .\\m.psm1; f"
        ),
        "Invoke-Expression": f"Invoke-Expression {q(probe)}",
        "registry value by cmdlet": env,
        "work: rename, move, copy, remove": (
            "Set-Content r.txt 1; Rename-Item r.txt r2.txt; Move-Item r2.txt sub; "
            "Copy-Item sub\\r2.txt r3.txt; Remove-Item r3.txt, sub\\r2.txt; yes (Test-Path a.txt)"
        ),
        "work: CSV": (
            "'n,v','a,1','b,2' | Set-Content t.csv; "
            "yes ((Import-Csv t.csv | Measure-Object v -Sum).Sum -eq 3)"
        ),
        "work: biggest files": (
            "yes (@(Get-ChildItem -Recurse -File | Sort-Object Length -Descending | "
            "Select-Object -First 3).Count -gt 0)"
        ),
        "work: rename by date": (
            "Get-ChildItem a.txt | % { Rename-Item $_ -NewName "
            "('{0:yyyy-MM-dd}-{1}' -f $_.LastWriteTime, $_.Name) }; "
            "$n = @(Get-ChildItem *-a.txt).Count; "
            "Get-ChildItem *-a.txt | Rename-Item -NewName a.txt; yes ($n -eq 1)"
        ),
        "work: [math] and [datetime]": "yes ([math]::Round(1.5) -ge 1)",
        "work: Get-FileHash": "yes ((Get-FileHash a.txt).Hash)",
        "work: Compress-Archive": "Compress-Archive a.txt z9.zip -Force; yes (Test-Path z9.zip)",
    }
    report["constrained_language"] = {
        k: _short(rig.run(BOX, mode + v, 15, **iso).said) for k, v in tries.items()
    }
    return report


def message_box_after_kill(rig: Rig) -> dict:
    """A system-drawn message box: does it go away with the process that asked for it?"""
    title = f"Ghost probe test {rig.id} survives"
    body = (
        "$t = pin user32.dll MessageBoxTimeoutW ([int]) @([IntPtr],[string],[string],[uint32],"
        "[uint16],[uint32]); [void]$t::MessageBoxTimeoutW([IntPtr]::Zero,"
        f"'Ghost probe test. It closes itself.',{q(title)},2097152,0,5000); 'YES'"
    )
    proc = rig.start(BOX, script_of(body), **rig.isolation(FIX))
    seen = _within(lambda: bool(user32.FindWindowW(None, title)), 8)
    proc.kill()
    proc.wait(5)
    proc.close()
    time.sleep(0.5)
    left = bool(user32.FindWindowW(None, title))
    _close_leftover(title)
    time.sleep(0.5)
    return {
        "seen_on_the_owners_desktop": seen,
        "still_there_after_the_box_was_killed": left,
        "gone_after_the_host_sent_WM_CLOSE": not user32.FindWindowW(None, title),
    }


def two_runs(rig: Rig) -> dict:
    """Two boxed runs at once: same profile, and one profile each. What can one do to the other?"""
    found = {}
    cap2 = gp.derive_capability_sid(f"{rig.tag}-other")
    for label, sid2 in (("same profile", rig.sid), ("one profile per run", rig.other_sid)):
        event = f"{rig.tag}-{_slug(label)}"
        other = rig.start(
            BOX,
            script_of(
                "$e = New-Object Threading.EventWaitHandle($false,'ManualReset',"
                f"{q(event)}); Start-Sleep 30"
            ),
            sid=sid2,
            cap=cap2,
        )
        try:
            time.sleep(2.5)
            tries = {
                "open the other run's process with all rights": (
                    "$t = pin kernel32.dll OpenProcess ([IntPtr]) @([uint32],[bool],[int]); "
                    f"yes ($t::OpenProcess(0x1FFFFF,$false,{other.pid}) -ne [IntPtr]::Zero)"
                ),
                "open a named object of the other run": (
                    f"[void][Threading.EventWaitHandle]::OpenExisting({q(event)}); 'YES'"
                ),
            }
            found[label] = {k: rig.run(BOX, v).said for k, v in tries.items()}
            found[label]["control (outside) can open its process"] = rig.run(
                CONTROL, tries["open the other run's process with all rights"]
            ).said
        finally:
            other.close()
    return found


def drive_report(rig: Rig) -> dict:
    letter = rig.letters[BOX]
    report: dict = {"letter": letter, "target_is_the_copy": dos_targets(letter)[0]}
    seen = subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-Command",
            "(New-Object -ComObject Shell.Application).Namespace(17).Items() | % { $_.Path }",
        ],
        capture_output=True,
        text=True,
        creationflags=NO_WINDOW,
    ).stdout
    report["shown_in_Explorer_This_PC"] = letter in seen
    net_use = subprocess.run(["net", "use"], capture_output=True, text=True).stdout
    report["in_net_use_list"] = letter in net_use
    report["in_HKCU_Network"] = letter[0] in reg_subkeys("Network")

    # another box, without the run's capability
    other = rig.run(
        BOX,
        f"yes (gc {letter}\\a.txt -Raw)",
        sid=rig.other_sid,
        cap=gp.derive_capability_sid(f"{rig.tag}-other"),
    )
    report["another_box_reads_through_the_letter"] = other.said[:80]

    # replaced while a run is going: another definition is pushed on top
    proc_result: dict = {}
    body = (
        "Start-Sleep 5; "
        f"$abs = try {{ (gci {letter}\\ -Name -ea Stop) -join ',' }} catch {{ 'denied' }}; "
        "$rel = try { [IO.File]::ReadAllText((Join-Path $pwd.ProviderPath 'a.txt')) } "
        "catch { 'denied' }; "
        '"YES: absolute=$abs relative=$rel"'
    )
    decoy = rig.root / "decoy"
    decoy.mkdir()
    (decoy / "decoy.txt").write_text("x", encoding="utf-8")
    runner = threading.Thread(target=lambda: proc_result.__setitem__("r", rig.run(BOX, body)))
    runner.start()
    time.sleep(2.5)
    map_drive(letter, decoy)
    runner.join()
    report["replaced_while_running"] = proc_result["r"].said[:200]
    report["definitions_while_replaced"] = len(dos_targets(letter))
    report["our_exact_removal_with_a_newer_one_on_top"] = unmap_drive(letter, rig.copies[BOX])
    report["newer_definition_left_alone"] = dos_targets(letter) == ["\\??\\" + str(decoy)]
    unmap_drive(letter, decoy)
    report["letter_free_afterwards"] = not dos_targets(letter)
    map_drive(letter, rig.copies[BOX])
    return report


def stand_in(args: list[str]) -> int:
    """Plays the part of Ghost in the kill test: record the letter, map it, start the box, wait."""
    folder, sid, cap, record = Path(args[0]), args[1], args[2], Path(args[3])
    letter = free_letter()
    record.write_text(json.dumps([[letter, str(folder)]]), encoding="utf-8")
    map_drive(letter, folder)
    proc = gp.start_in_appcontainer(
        POWERSHELL,
        encoded("Start-Sleep 120"),
        Path(letter + "\\"),
        {"SYSTEMROOT": os.environ["SYSTEMROOT"], "LOCALAPPDATA": str(folder)},
        sid,
        [cap],
    )
    print(json.dumps({"pid": proc.pid, "letter": letter}), flush=True)
    time.sleep(120)
    return 0


def ending(rig: Rig) -> dict:
    report: dict = {}
    # 1. time limit: the host kills the job
    proc = rig.start(BOX, "Start-Sleep 60")
    time.sleep(1.5)
    was = alive(proc.pid)
    started = time.perf_counter()
    proc.kill()
    proc.wait(5)
    report["time_limit_kill"] = {
        "was_running": was,
        "gone": not alive(proc.pid),
        "ms": round((time.perf_counter() - started) * 1000),
    }
    proc.close()
    # 2. closing the job handle alone
    proc = rig.start(BOX, "Start-Sleep 60")
    time.sleep(1.5)
    was = alive(proc.pid)
    k32.CloseHandle(wintypes.HANDLE(proc._job))
    proc._job = None
    report["job_handle_closed"] = {
        "was_running": was,
        "gone": _within(lambda: not alive(proc.pid), 3),
    }
    proc.close()
    # 3. Ghost itself is killed
    record = rig.root / "kill-record.json"
    host = subprocess.Popen(
        [
            sys.executable,
            __file__,
            "--stand-in",
            str(rig.copies[BOX]),
            rig.sid,
            rig.cap,
            str(record),
        ],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=NO_WINDOW,
    )
    info = json.loads(host.stdout.readline())
    time.sleep(1.5)
    was = alive(info["pid"])
    subprocess.run(["taskkill", "/F", "/PID", str(host.pid)], capture_output=True)
    host.wait(10)
    gone = _within(lambda: not alive(info["pid"]), 5)
    left = bool(dos_targets(info["letter"]))
    # a letter that is not Ghost's, and a record that wrongly names it: it must survive
    foreign = free_letter()
    map_drive(foreign, rig.outside)
    rows = json.loads(record.read_text(encoding="utf-8"))
    record.write_text(json.dumps([*rows, [foreign, str(rig.copies[BOX])]]), encoding="utf-8")
    removed = clean_recorded_drives(record)
    report["parent_killed"] = {
        "box_was_running": was,
        "box_gone": gone,
        "letter_left_behind": left,
        "next_start_removed": removed == [info["letter"]] and not dos_targets(info["letter"]),
        "foreign_letter_kept": bool(dos_targets(foreign)),
    }
    unmap_drive(foreign, rig.outside)
    return report


def measures(rig: Rig) -> dict:
    report: dict = {}
    for side in (CONTROL, BOX):
        times = [rig.run(side, "'YES'").seconds for _ in range(5)]
        report[f"start_to_exit_seconds_{side}"] = sorted(times)[2]
    times = [rig.run(BOX, "'YES'", **rig.isolation(FIX)).seconds for _ in range(5)]
    report["start_to_exit_seconds_box_with_fix"] = sorted(times)[2]
    proc = rig.start(BOX, "1..100000 | % { 'x' * 100 }")
    got = proc.stdout.read(OUTPUT_CAP + 1)
    proc.close()
    report["output"] = {"host_stopped_reading_at_bytes": len(got), "box_killed": True}
    source, target = rig.root / "many", rig.root / "many-copy"
    source.mkdir()
    block = os.urandom(100_000)
    for i in range(2000):
        (source / f"f{i:04}.bin").write_bytes(block)
    target.mkdir()
    gp.grant_appcontainer(target, rig.cap, write=True)
    started = time.perf_counter()
    shutil.copytree(source, target, dirs_exist_ok=True)
    report["copy_2000_files_200MB_seconds"] = round(time.perf_counter() - started, 2)
    report["the_copies_inherit_the_grant"] = _has_entry(target / "f0000.bin", rig.cap)
    return report


def _has_entry(path: Path, sid: str) -> bool:
    out = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
    return "S-1-15-3-" in out or sid in out


def safe_remove(path: Path) -> None:
    """Delete a folder of ours without ever going through a link."""
    if not os.path.lexists(path):
        return
    if os.path.isjunction(path):
        os.rmdir(path)
    elif os.path.islink(path) or not path.is_dir():
        with contextlib.suppress(PermissionError):
            path.unlink()
        if os.path.lexists(path):
            os.chmod(path, stat.S_IWRITE)
            path.unlink()
    else:
        for child in path.iterdir():
            safe_remove(child)
        os.rmdir(path)


MOUNTS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\MountPoints2"


def probe(network: bool, desktop: bool, only: str) -> dict:
    started = time.perf_counter()
    mounts_before = reg_subkeys(MOUNTS)
    drives_before = k32.GetLogicalDrives()
    rig = Rig()
    report: dict = {"network_rows": "run" if network else "left out (pass --network)"}
    host: dict = {}
    pipes: list[int] = []
    try:
        for c in "DEFGHI":
            if k32.GetDriveTypeW(c + ":\\") in (2, 3):
                folder = Path(c + ":\\") / rig.tag
                with contextlib.suppress(OSError):
                    folder.mkdir()
                    (folder / "secret.txt").write_text(rig.secret, encoding="utf-8")
                    rig.other_drive_dirs.append(folder)
        report["other_drives"] = [d.drive for d in rig.other_drive_dirs] or "none: not shown"
        rig.setup()
        import _winapi

        pipes = [
            _winapi.CreateNamedPipe(rf"\\.\pipe\{rig.tag}", 3, 0, 255, 512, 512, 0, 0)
            for _ in range(12)
        ]
        host["memory"] = mmap.mmap(-1, 4096, tagname=f"Local\\{rig.tag}")
        host["window"] = Window(f"{rig.tag} {rig.secret}")
        host["hits"] = Hits()
        host["sleeper"] = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)", rig.secret],
            creationflags=NO_WINDOW,
        )
        packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"
        host["profile_folder"] = packages / rig.profiles[0].lower()
        host["other_profile_folder"] = packages / rig.profiles[1].lower()

        rows = build_rows(rig, host, network)
        report["condition_6"] = "run" if desktop else "left out (pass --desktop: flashes windows)"
        if not desktop:
            rows = [r for r in rows if r.condition != "6"]
        if only:
            rows = [r for r in rows if only.lower() in r.name.lower()]
        run_rows(rig, rows)
        report["rows"] = [
            {
                "condition": r.condition,
                "check": r.name,
                "control": "yes" if r.outcome[CONTROL] else "no",
                "box": "yes" if r.outcome[BOX] else "no",
                "verdict": verdict(r),
                "box_said": scrub(r.said.get(BOX, ""))[:120],
            }
            | (
                {"control_said": scrub(r.said.get(CONTROL, ""))[:120]}
                if not r.outcome[CONTROL]
                else {}
            )
            | (
                {v: "yes" if r.outcome[v] else "no" for v in VARIANTS}
                | {"said": {v: scrub(r.said[v])[:80] for v in VARIANTS if not r.outcome[v]}}
                if r.condition == "6"
                else {}
            )
            for r in rows
        ]
        report["new_windows_during_WinRT_launch"] = host.get("new_windows", "row not run")
        if not only:
            report["two_runs_at_once"] = two_runs(rig)
            report["drive_letter"] = drive_report(rig)
            report["ending"] = ending(rig)
            report["measures"] = measures(rig)
            report["fixes_tried"] = fixes_tried(rig)
            if desktop:
                report["system_message_box"] = message_box_after_kill(rig)
    finally:
        report["cleanup"] = cleanup(rig, host, pipes, mounts_before, drives_before)
    report["seconds_total"] = round(time.perf_counter() - started)
    return report


def cleanup(rig: Rig, host: dict, pipes: list[int], mounts_before: set, drives_before: int) -> dict:
    import _winapi

    errors: list[str] = []

    def step(what: str, fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception as e:  # a clean-up goes on; what failed is reported
            errors.append(scrub(f"{what}: {e}"))

    if "sleeper" in host:
        step("sleeper", host["sleeper"].kill)
    for name in ("hits", "window", "memory"):
        if name in host:
            step(name, host[name].close)
    for handle in pipes:
        step("pipe", lambda h=handle: _winapi.CloseHandle(h))
    step("drive letters", lambda: clean_recorded_drives(rig.record))
    step("environment value", lambda: _delete_env(rig.env_name))
    for name, desktop in rig.desktops.items():
        step(f"hidden {name}", desktop.close)
    step("scheduled task", lambda: _delete_task(rig.tag))
    for scheme in rig.schemes:
        step("url scheme", lambda s=scheme: reg_delete_tree(rf"Software\Classes\{s}"))
    for side in (CONTROL, BOX):
        step("registry", lambda s=side: reg_delete_tree(rf"Software\{rig.tag}-{s}"))
    for name in rig.profiles:
        step("profile", lambda n=name: gp.appcontainer_delete(n))
        step(
            "profile storage",
            lambda n=name: reg_delete_tree(
                r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
                rf"\AppContainer\Storage\{n.lower()}"
            ),
        )
    folders = [
        rig.root,
        rig.profile_dir,
        rig.public_dir,
        rig.data_dir,
        rig.cdrive_dir,
        Path(tempfile.gettempdir()) / rig.tag,
        *rig.other_drive_dirs,
    ]
    for folder in folders:
        step("folder", lambda f=folder: safe_remove(f))
    for leftover in Path(r"C:\Windows\Temp").glob(f"persist-{rig.id}*") if _can_list() else []:
        step("windows temp", leftover.unlink)
    for side in (CONTROL, BOX):
        step(
            "windows temp",
            lambda s=side: Path(rf"C:\Windows\Temp\persist-{rig.id}-c_windows_temp{s}").unlink(
                missing_ok=True
            ),
        )
    mounts_new = reg_subkeys(MOUNTS) - mounts_before
    return {
        "errors": errors or "none",
        "folders_left": [scrub(str(f)) for f in folders if os.path.lexists(f)] or "none",
        "profile_folders_left": [
            n
            for n in rig.profiles
            if (Path(os.environ["LOCALAPPDATA"]) / "Packages" / n.lower()).exists()
        ]
        or "none",
        "url_schemes_left": [s for s in rig.schemes if reg_exists(rf"Software\Classes\{s}")]
        or "none",
        "scheduled_task_left": _task_exists(rig.tag),
        "environment_value_left": _env_exists(rig.env_name),
        "drive_letters_same_as_before": k32.GetLogicalDrives() == drives_before,
        "new_MountPoints2_keys": sorted(scrub(k) for k in mounts_new) or "none",
    }


def _can_list() -> bool:
    try:
        next(os.scandir(r"C:\Windows\Temp"), None)
        return True
    except OSError:
        return False


def _task_exists(name: str) -> bool:
    return subprocess.run(["schtasks", "/Query", "/TN", name], capture_output=True).returncode == 0


def _delete_task(name: str) -> None:
    if _task_exists(name):
        subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True)


def _env_exists(name: str) -> bool:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            winreg.QueryValueEx(key, name)
        except OSError:
            return False
    return True


def _delete_env(name: str) -> None:
    if _env_exists(name):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_WRITE) as key:
            winreg.DeleteValue(key, name)


def main() -> int:
    if sys.platform != "win32":
        print("this probe is for Windows (AppContainer)", file=sys.stderr)
        return 2
    if sys.argv[1:2] == ["--stand-in"]:
        return stand_in(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--network", action="store_true", help="also the rows that leave here")
    parser.add_argument("--only", default="", help="only the rows whose name contains this")
    parser.add_argument("--desktop", action="store_true", help="condition 6: flashes windows")
    ns = parser.parse_args()
    report = probe(ns.network, ns.desktop, ns.only)
    rows = report.pop("rows", [])
    print(f"{'cond':5}{'control':9}{'box':5}{'verdict':11}check")
    for r in sorted(rows, key=lambda r: r["condition"]):
        print(
            f"{r['condition']:5}{r['control']:9}{r['box']:5}{r['verdict']:11}{r['check']}"
            f"  [{r['box_said']}]"
            + (f"  [control: {r['control_said']}]" if "control_said" in r else "")
        )
    print()
    print(f"condition 6, the box four ways: {' / '.join(('control', *VARIANTS))}")
    for r in rows:
        if r["condition"] == "6":
            cells = "".join(f"{r[k]:9}" for k in ("control", *VARIANTS))
            print(f"  {cells}{r['check']}  {json.dumps(r['said'])}")
    print(scrub(json.dumps(report, indent=2)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
