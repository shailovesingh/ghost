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
