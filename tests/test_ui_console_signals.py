"""A real Ctrl+C and a real Ctrl+Break against `ghost ui` (A122; `pytest -m ui`, Windows only).

uvicorn 0.58 re-raises the signals it captured once it has shut down, so without Ghost's
override a Ctrl+C ended in a KeyboardInterrupt traceback and a Ctrl+Break killed the process
before `serve()` could clean up. These tests send the real console events, which no call to
`handle_exit` can stand in for.

The child has a console of its own (hidden), so nothing happens to the console pytest runs in.
Only the child is ever ended, by its process id."""

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.ui,
    pytest.mark.usefixtures("loopback"),
    pytest.mark.skipif(sys.platform != "win32", reason="Windows console events"),
]

CHILD = Path(__file__).parent / "ui_ctrl_child.py"

# Run in a helper process, never in pytest: it leaves its own console, joins the child's, ignores
# the event itself and sends it to everything on that console (the child).
SENDER = """
import ctypes, sys, time
k = ctypes.windll.kernel32
pid, event = int(sys.argv[1]), int(sys.argv[2])
k.FreeConsole()
assert k.AttachConsole(pid), "AttachConsole failed"
k.SetConsoleCtrlHandler(None, True)  # ignores Ctrl+C ...
# ... and this one takes any event (Ctrl+Break too) and says it is handled
handler = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(lambda event: 1)
assert k.SetConsoleCtrlHandler(handler, True)
assert k.GenerateConsoleCtrlEvent(event, 0), "GenerateConsoleCtrlEvent failed"
time.sleep(0.5)
"""
CTRL_C, CTRL_BREAK = 0, 1


class Child:
    def __init__(self, tmp_path: Path) -> None:
        self.out = tmp_path / "out"
        self.out.mkdir()
        root = tmp_path / "root"
        root.mkdir()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GHOST_", "GROQ_", "OPENAI_", "LANGCHAIN_", "LANGSMITH_"))
        }
        env.update(
            GHOST_ALLOWED_ROOTS=json.dumps([str(root)]),
            GROQ_API_KEY="dummy-key-not-real",
            GHOST_CHILD_OUT=str(self.out),
            PYTHONUNBUFFERED="1",
        )
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0  # SW_HIDE
        self.proc = subprocess.Popen(
            [sys.executable, str(CHILD)],
            cwd=tmp_path,  # no .env here
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startup,
            text=True,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.stderr: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        self.stdout_text = ""

    def _read(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr.append(line)
            self.lines.put(line)

    def url(self) -> str:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=1)
            except queue.Empty:
                if self.proc.poll() is not None:
                    pytest.fail("the child ended early: " + "".join(self.stderr))
                continue
            if "http://127.0.0.1:" in line:
                return line.strip().split()[-1]
        raise AssertionError("no address from the child: " + "".join(self.stderr))

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(10)


def send_event(pid: int, event: int) -> None:
    done = subprocess.run(
        [sys.executable, "-c", SENDER, str(pid), str(event)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("event", [CTRL_C, CTRL_BREAK], ids=["ctrl-c", "ctrl-break"])
def test_a_real_console_event_ends_ghost_ui_cleanly(tmp_path, event):
    from websockets.sync.client import connect

    child = Child(tmp_path)
    try:
        url = child.url()
        base, token = url.split("/#t=")
        with connect(base.replace("http", "ws") + "/ws", origin=base) as ws:
            ws.send(json.dumps({"type": "hello", "token": token}))
            ws.send(json.dumps({"type": "start", "task": "ask me"}))
            kinds: list[str] = []
            while "approval" not in kinds:  # the task is running and waiting for an answer
                kinds.append(json.loads(ws.recv(timeout=20))["type"])

            send_event(child.proc.pid, event)
            try:
                code = child.proc.wait(20)
            except subprocess.TimeoutExpired:
                pytest.fail("ghost ui did not end after the console event")

        stderr = "".join(child.stderr)
        assert "Traceback" not in stderr, stderr
        assert "KeyboardInterrupt" not in stderr, stderr
        # the task was cancelled (so its open question ended as cancelled) ...
        assert (child.out / "answer").read_text() == "cancelled"
        # ... `serve` came back, so the clean-up ran and the exit is the normal one
        assert (child.out / "after").read_text() == "0"
        assert code == 0, stderr
    finally:
        child.kill()
