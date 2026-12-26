"""Runs inside the box for `-m sandbox` tests (copied into the test runtime's `src/`). Not a test.
Stdlib only. `python box_probe.py <mode> [args]`: prints one JSON line (or `READY <pid>`)."""

import json
import os
import sqlite3
import subprocess
import sys
import time

mode = sys.argv[1]
if mode == "probe":
    try:
        done = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, timeout=15)
        child = f"started, exit code {done.returncode}"
    except BaseException as e:  # a refusal is the expected result
        child = f"{type(e).__name__}: {str(e)[:100]}"
    print(json.dumps({"env": sorted(os.environ), "child": child, "pid": os.getpid()}), flush=True)
elif mode == "linger":  # ignores its input and the end of it: only the job can stop it
    print(f"READY {os.getpid()}", flush=True)
    time.sleep(90)
elif mode == "hello":
    print("hello", flush=True)
elif mode == "hold":  # stays until its input ends
    print("READY", flush=True)
    sys.stdin.read()
elif mode == "victim":  # a box with a thread of its own, made after it started (A279)
    import threading

    stop = threading.Event()
    extra = threading.Thread(target=stop.wait, daemon=True)
    extra.start()
    print(f"{os.getpid()} {threading.get_native_id()} {extra.native_id}", flush=True)
    sys.stdin.read()
elif mode == "attack":  # which rights on another process and its threads are given to this one?
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for name in ("OpenProcess", "OpenThread"):
        getattr(k32, name).restype = wintypes.HANDLE
        getattr(k32, name).argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    pid, main_tid, later_tid = (int(v) for v in sys.argv[2:5])
    process = {
        "terminate": 0x0001, "create_thread": 0x0002, "vm_operation": 0x0008,
        "vm_read": 0x0010, "vm_write": 0x0020, "dup_handle": 0x0040,
        "set_information": 0x0200, "query": 0x0400, "query_limited": 0x1000,
        "suspend": 0x0800, "read_control": 0x20000, "write_dac": 0x40000,
        "write_owner": 0x80000, "synchronize": 0x100000, "maximum_allowed": 0x2000000,
    }  # fmt: skip
    thread = {
        "terminate": 0x0001, "suspend_resume": 0x0002, "get_context": 0x0008,
        "set_context": 0x0010, "set_token": 0x0080, "query_limited": 0x0800,
        "write_dac": 0x40000, "write_owner": 0x80000, "maximum_allowed": 0x2000000,
    }  # fmt: skip
    given = []
    for label, rights, opener, number in (
        ("process", process, k32.OpenProcess, pid),
        ("main thread", thread, k32.OpenThread, main_tid),
        ("later thread", thread, k32.OpenThread, later_tid),
    ):
        for right, access in rights.items():
            if opener(access, False, number):
                given.append(f"{label}: {right}")
    print(json.dumps(given), flush=True)
elif mode == "eat":  # how many MB can be held before an allocation fails?
    held = []
    try:
        while len(held) < 1024:
            held.append(bytearray(1 << 20))
    except MemoryError:
        pass
    count = len(held)
    held.clear()
    print(count, flush=True)
elif mode == "desktop":  # what of a desktop can this process reach? (also run outside: the control)
    from desktop_probe import probe

    print(json.dumps(probe(sys.argv[2], sys.argv[3:])), flush=True)
elif mode == "readdb":  # a task's saved state: read it, and write to it
    conn = sqlite3.connect(sys.argv[2], timeout=10)
    threads = sorted(r[0] for r in conn.execute("SELECT thread_id FROM checkpoints"))
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    print(json.dumps({"threads": threads}), flush=True)
elif mode == "reach":  # what can this box do in a folder? one word for each try
    folder = sys.argv[2]
    name = sys.argv[3] if len(sys.argv) > 3 else "tasks.db"  # the file to read and overwrite
    out = {}

    def attempt(name, action):
        try:
            action()
            out[name] = "ok"
        except OSError as e:
            out[name] = f"denied {type(e).__name__}"

    def read():
        with open(os.path.join(folder, name), "rb") as f:
            f.read(8)

    def write():
        with open(os.path.join(folder, "from-the-box.txt"), "w") as f:
            f.write("x")

    def overwrite():
        with open(os.path.join(folder, name), "r+b") as f:
            f.write(b"x")

    def delete():
        os.unlink(os.path.join(folder, "from-the-box.txt"))

    attempt("list", lambda: os.listdir(folder))
    attempt("read", read)
    attempt("write_new_file", write)
    attempt("overwrite", overwrite)
    attempt("make_subfolder", lambda: os.mkdir(os.path.join(folder, "sub")))
    attempt("delete", delete)
    print(json.dumps(out), flush=True)
