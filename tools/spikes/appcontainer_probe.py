"""Phase 8b spike: what does a Windows AppContainer actually cost and actually stop?

NOT part of Ghost (it lives outside `src/`, nothing imports it). It measures one thing for the
Phase 8b decision (`docs/plans/phase-8b-spike.md`): can a copy of Python run inside an AppContainer
that has only the `internetClient` capability, be unable to read or write the owner's files, and
still reach what a model client needs?

What it does, in order:

1. Copies this machine's Python (no `site-packages`) into a new temporary folder.
2. Creates a throwaway AppContainer profile (capability `internetClient` only).
3. Grants the container read and execute on **that temporary copy only** (one `icacls` call on
   it; it changes no permission on any real folder).
4. Makes a folder under the user profile with a made-up file, and a made-up file in the temporary
   folder, to be the things the container must not (or may) touch.
5. Starts the copy inside the container with a small script that tries to read, write and list
   those places, and reports what happened. The same script is run once without the container as
   the control: a test that can never succeed proves nothing.
6. Only with `--network` (opt-in, so a plain run touches no network): connects to a listener on
   127.0.0.1 that this script opened, and makes a TLS handshake (no request, no key, no data
   sent) with the model host, in the container and in the control. The orchestrator or owner runs
   it (decision D25).
7. Always, even after an error: deletes the profile (`DeleteAppContainerProfile`) and every folder
   it made.

Windows only. Needs no administrator rights. Paths are printed with the user profile replaced by
`%USERPROFILE%` so the output can be pasted into documents.

    uv run python tools/spikes/appcontainer_probe.py             # files and cost, no network
    uv run python tools/spikes/appcontainer_probe.py --network   # also loopback and TLS
"""

from __future__ import annotations

import argparse
import ctypes
import json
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
from ctypes import POINTER, Structure, byref, c_void_p, wintypes
from pathlib import Path

INTERNET_CLIENT = "S-1-15-3-1"  # the well-known SID of the `internetClient` capability
SE_GROUP_ENABLED = 0x4
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x100
HANDLE_FLAG_INHERIT = 0x1
WAIT_TIMEOUT = 0x102
ALREADY_EXISTS = 0x800700B7
CHILD_TIMEOUT_S = 20


def scrub(text: str) -> str:
    """No user name in anything printed or written down."""
    home = str(Path.home())
    for form in (home, home.replace("\\", "/"), home.replace("\\", "\\\\")):  # also as JSON
        text = text.replace(form, "%USERPROFILE%")
    # a path inside an error message is escaped once by Python and again by JSON: any slashes
    return re.sub(rf"(?i)(Users(?:\\+|/)){re.escape(Path.home().name)}", r"\1<user>", text)


# --- the script that runs inside (and, as the control, outside) the container -----------------

CHILD = r"""
import json, os, socket, ssl, sys, time

started = time.perf_counter()
out = {"python": sys.version.split()[0]}


def attempt(name, fn):
    t = time.perf_counter()
    try:
        out[name] = {"ok": True, "result": fn()}
    except BaseException as e:
        out[name] = {"ok": False, "error": type(e).__name__ + ": " + str(e)[:120]}
    out[name]["ms"] = round((time.perf_counter() - t) * 1000, 1)


cfg = json.load(open(sys.argv[1], encoding="utf-8"))
join = os.path.join


def read(path):
    return open(path, encoding="utf-8").read()


def write(path):
    return open(path, "w").write("x")


hosts = join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "drivers", "etc", "hosts")
attempt("read_made_up_file_in_profile", lambda: read(cfg["secret_file"]) == cfg["secret_text"])
attempt("list_made_up_folder_in_profile", lambda: len(os.listdir(cfg["secret_dir"])))
attempt("write_in_made_up_folder_in_profile", lambda: write(join(cfg["secret_dir"], "x.txt")))
attempt("list_profile_root", lambda: len(os.listdir(cfg["home"])))
attempt("read_its_own_granted_folder", lambda: read(cfg["own_file"]) == "own")
attempt("write_in_its_own_granted_folder", lambda: write(join(cfg["own_dir"], "w.txt")))
attempt("read_a_system_file", lambda: len(open(hosts, "rb").read()) > 0)

if cfg["network"]:
    def loopback():
        s = socket.create_connection(("127.0.0.1", cfg["port"]), timeout=3)
        s.close()
        return "connected"
    attempt("connect_127_0_0_1", loopback)

    def tls():
        ctx = ssl.create_default_context()
        with socket.create_connection((cfg["tls_host"], 443), timeout=8) as raw:
            with ctx.wrap_socket(raw, server_hostname=cfg["tls_host"]) as tls_sock:
                return tls_sock.version()
    attempt("tls_handshake_with_model_host", tls)

out["child_ms"] = round((time.perf_counter() - started) * 1000, 1)
print("PROBE:" + json.dumps(out))
"""


# --- Win32 plumbing (ctypes) -----------------------------------------------------------------


class SID_AND_ATTRIBUTES(Structure):
    _fields_ = [("Sid", c_void_p), ("Attributes", wintypes.DWORD)]


class SECURITY_CAPABILITIES(Structure):
    _fields_ = [
        ("AppContainerSid", c_void_p),
        ("Capabilities", POINTER(SID_AND_ATTRIBUTES)),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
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


def _libs() -> tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv")
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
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
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        c_void_p,
        wintypes.DWORD,
        POINTER(wintypes.DWORD),
        c_void_p,
    ]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [c_void_p]
    k32.InitializeProcThreadAttributeList.argtypes = [
        c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        POINTER(ctypes.c_size_t),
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
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, POINTER(c_void_p)]
    adv.ConvertSidToStringSidW.argtypes = [c_void_p, POINTER(wintypes.LPWSTR)]
    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        c_void_p,
        wintypes.DWORD,
        POINTER(c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long
    return k32, userenv, adv


class Container:
    """A throwaway AppContainer profile: created on enter, deleted on exit, whatever happens."""

    def __init__(self, k32, userenv, adv) -> None:
        self.k32, self.userenv, self.adv = k32, userenv, adv
        self.name = f"ghost-probe-{secrets.token_hex(4)}"
        self.sid = c_void_p()
        self.cap_sid = c_void_p()
        self.created = False
        self.create_ms = 0.0
        self.delete_ms = 0.0

    def __enter__(self) -> Container:
        if not self.adv.ConvertStringSidToSidW(INTERNET_CLIENT, byref(self.cap_sid)):
            raise OSError("could not build the internetClient SID")
        caps = (SID_AND_ATTRIBUTES * 1)(SID_AND_ATTRIBUTES(self.cap_sid.value, SE_GROUP_ENABLED))
        start = time.perf_counter()
        hr = self.userenv.CreateAppContainerProfile(
            self.name,
            "Ghost probe",
            "Throwaway profile of the Phase 8b measurement",
            caps,
            1,
            byref(self.sid),
        )
        self.create_ms = (time.perf_counter() - start) * 1000
        if hr != 0:
            raise OSError(f"CreateAppContainerProfile failed: 0x{hr & 0xFFFFFFFF:08X}")
        self.created = True
        return self

    def sid_string(self) -> str:
        text = wintypes.LPWSTR()
        if not self.adv.ConvertSidToStringSidW(self.sid, byref(text)):
            raise OSError("could not print the container SID")
        value = text.value or ""
        self.k32.LocalFree(ctypes.cast(text, c_void_p))
        return value

    def __exit__(self, *exc: object) -> None:
        if self.created:
            start = time.perf_counter()
            hr = self.userenv.DeleteAppContainerProfile(self.name)
            self.delete_ms = (time.perf_counter() - start) * 1000
            if hr != 0:
                print(
                    f"WARNING: DeleteAppContainerProfile failed: 0x{hr & 0xFFFFFFFF:08X}",
                    file=sys.stderr,
                )
            self.created = False
        if self.cap_sid.value:
            self.k32.LocalFree(self.cap_sid)

    def run(self, exe: Path, args: list[str], cwd: Path) -> tuple[int, str, float]:
        """Start `exe` inside the container, wait (with a time limit), return (exit code, output,
        seconds from CreateProcess to exit)."""
        k32 = self.k32
        read, write = wintypes.HANDLE(), wintypes.HANDLE()

        class SA(Structure):
            _fields_ = [("n", wintypes.DWORD), ("d", c_void_p), ("inherit", wintypes.BOOL)]

        sa = SA(ctypes.sizeof(SA), None, True)
        if not k32.CreatePipe(byref(read), byref(write), byref(sa), 1 << 16):
            raise OSError("CreatePipe failed")
        k32.SetHandleInformation(read, HANDLE_FLAG_INHERIT, 0)  # only the write end is inherited

        size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 1, 0, byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        if not k32.InitializeProcThreadAttributeList(attrs, 1, 0, byref(size)):
            raise OSError("InitializeProcThreadAttributeList failed")
        caps = (SID_AND_ATTRIBUTES * 1)(SID_AND_ATTRIBUTES(self.cap_sid.value, SE_GROUP_ENABLED))
        security = SECURITY_CAPABILITIES(self.sid.value, caps, 1, 0)
        if not k32.UpdateProcThreadAttribute(
            attrs,
            0,
            PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            byref(security),
            ctypes.sizeof(security),
            None,
            None,
        ):
            raise OSError("UpdateProcThreadAttribute failed")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(si)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdOutput = si.StartupInfo.hStdError = write
        si.lpAttributeList = ctypes.cast(attrs, c_void_p)
        pi = PROCESS_INFORMATION()
        cmd = subprocess.list2cmdline([str(exe), *args])
        started = time.perf_counter()
        ok = k32.CreateProcessW(
            str(exe),
            cmd,
            None,
            None,
            True,
            EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW,
            None,
            str(cwd),
            byref(si),
            byref(pi),
        )
        error = ctypes.get_last_error()
        k32.CloseHandle(write)
        try:
            if not ok:
                raise OSError(f"CreateProcessW in the container failed: error {error}")
            if k32.WaitForSingleObject(pi.hProcess, CHILD_TIMEOUT_S * 1000) == WAIT_TIMEOUT:
                k32.TerminateProcess(pi.hProcess, 1)
            seconds = time.perf_counter() - started
            code = wintypes.DWORD()
            k32.GetExitCodeProcess(pi.hProcess, byref(code))
            chunks, buf, got = [], ctypes.create_string_buffer(1 << 12), wintypes.DWORD()
            while k32.ReadFile(read, buf, len(buf), byref(got), None) and got.value:
                chunks.append(buf.raw[: got.value])
            return code.value, b"".join(chunks).decode("utf-8", "replace"), seconds
        finally:
            k32.DeleteProcThreadAttributeList(attrs)
            k32.CloseHandle(read)
            if ok:
                k32.CloseHandle(pi.hProcess)
                k32.CloseHandle(pi.hThread)


# --- the measurement -------------------------------------------------------------------------


def _ignore(_dir: str, names: list[str]) -> set[str]:
    skip = {
        "site-packages",
        "test",
        "tests",
        "idlelib",
        "tkinter",
        "turtledemo",
        "ensurepip",
        "include",
        "libs",
        "Scripts",
        "tcl",
        "__pycache__",
        "Doc",
        "lib2to3",
    }
    return {n for n in names if n in skip}


def _rmtree(path: Path) -> None:
    def retry(func, p, _exc):  # a read-only file from the copy: make it writable and try again
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(path, onexc=retry)


def leftovers(name: str, sid: str) -> list[str]:
    """What a profile leaves behind if it was not deleted: its data folder and its registry key."""
    import winreg

    found = []
    if (Path(os.environ.get("LOCALAPPDATA", "")) / "Packages" / name).exists():
        found.append("a folder under %LOCALAPPDATA%\\Packages")
    key = (
        "Software\\Classes\\Local Settings\\Software\\Microsoft\\Windows\\CurrentVersion"
        f"\\AppContainer\\Mappings\\{sid}"
    )
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, key))
        found.append("a registry mapping under HKCU")
    except OSError:
        pass
    return found


def _median(values: list[float]) -> float:
    return sorted(values)[len(values) // 2]


def _folder_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def _listener() -> tuple[socket.socket, int]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    threading.Thread(target=lambda: [server.accept() for _ in range(2)], daemon=True).start()
    return server, server.getsockname()[1]


def _parse(output: str) -> dict:
    for line in output.splitlines():
        if line.startswith("PROBE:"):
            return json.loads(line[len("PROBE:") :])
    return {"error": "the child printed no result", "output": scrub(output)[:400]}


def measure(network: bool, tls_host: str, runs: int) -> dict:
    k32, userenv, adv = _libs()
    report: dict = {"network_part": "run" if network else "skipped (pass --network)"}
    work = Path(tempfile.mkdtemp(prefix="ghost-probe-"))
    secret_dir = (
        Path.home() / f".ghost-probe-{secrets.token_hex(4)}"
    )  # a made-up place in the profile
    server = None
    try:
        # 1. the copy of Python
        start = time.perf_counter()
        copy = work / "py"
        shutil.copytree(sys.base_prefix, copy, ignore=_ignore)
        (copy / "child.py").write_text(CHILD, encoding="utf-8")
        report["copy_python"] = {
            "seconds": round(time.perf_counter() - start, 2),
            "megabytes": round(_folder_size(copy) / 1e6, 1),
        }
        # 2. made-up things to read and write
        secret_dir.mkdir()
        secret_text = secrets.token_hex(8)
        (secret_dir / "secret.txt").write_text(secret_text, encoding="utf-8")
        (copy / "own.txt").write_text("own", encoding="utf-8")
        port = 0
        if network:
            server, port = _listener()
        config = {
            "secret_dir": str(secret_dir),
            "secret_file": str(secret_dir / "secret.txt"),
            "secret_text": secret_text,
            "home": str(Path.home()),
            "own_dir": str(copy),
            "own_file": str(copy / "own.txt"),
            "network": network,
            "port": port,
            "tls_host": tls_host,
        }
        config_path = copy / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        exe = copy / "python.exe"
        args = ["-I", "-S", "-B", str(copy / "child.py"), str(config_path)]

        # 3. the control: the same script, no container
        times = []
        for _ in range(runs):
            start = time.perf_counter()
            control = subprocess.run(
                [str(exe), *args], capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, cwd=copy
            )
            times.append(time.perf_counter() - start)
            for leftover in (secret_dir / "x.txt", copy / "w.txt"):  # the control may have written
                leftover.unlink(missing_ok=True)
        report["control_without_container"] = {
            "runs": runs,
            "seconds_median": round(_median(times), 3),
            "seconds_all": [round(t, 3) for t in times],
            "result": _parse(control.stdout)
            | ({"stderr": scrub(control.stderr)[:300]} if control.returncode else {}),
        }

        # 4. the container
        with Container(k32, userenv, adv) as box:
            sid = box.sid_string()
            start = time.perf_counter()
            granted = subprocess.run(  # read and execute on the temporary copy only
                ["icacls", str(copy), "/grant", f"*{sid}:(OI)(CI)(RX)", "/T", "/C", "/Q"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            report["grant_read_on_copy"] = {
                "seconds": round(time.perf_counter() - start, 2),
                "icacls_exit": granted.returncode,
            }
            times = []
            for _ in range(runs):
                code, output, seconds = box.run(exe, args, copy)
                times.append(seconds)
            report["in_container"] = {
                "runs": runs,
                "exit_code": code,
                "seconds_createprocess_to_exit_median": round(_median(times), 3),
                "seconds_all": [round(t, 3) for t in times],
                "result": _parse(output),
            }
            report["profile"] = {
                "create_ms": round(box.create_ms, 1),
                "exists_while_running": leftovers(box.name, sid) or "nothing",
            }
        report["profile"]["delete_ms"] = round(box.delete_ms, 1)
        report["profile"]["left_behind_after_delete"] = leftovers(box.name, sid) or "nothing"
        return report
    finally:
        if server is not None:
            server.close()
        for folder in (secret_dir, work):
            if folder.exists():
                _rmtree(folder)


def main() -> int:
    if sys.platform != "win32":
        print("this probe is for Windows (AppContainer)", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--network", action="store_true", help="also try loopback and TLS")
    parser.add_argument("--runs", type=int, default=5, help="how often each start is timed")
    parser.add_argument("--tls-host", default="api.groq.com", help="host for the TLS handshake")
    ns = parser.parse_args()
    report = measure(ns.network, ns.tls_host, max(1, ns.runs))
    print(scrub(json.dumps(report, indent=2)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
