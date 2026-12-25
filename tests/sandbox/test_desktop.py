"""`-m sandbox`: the box cannot see or touch the owner's desktop (A257), with the same tries outside
it as the control. A real box, a real desktop of its own; nothing seen is kept or printed. The
control flashes one small message box for 0.6 s and presses F24, which is bound to nothing."""

import ctypes
import json
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("ctypes.wintypes")

from real_box import _real_box_fixture  # noqa: E402, F401  (the fixture `real_box`)

from ghost import platform as ghost_platform  # noqa: E402
from ghost import sandbox  # noqa: E402

pytestmark = pytest.mark.sandbox

HERE = Path(__file__).parent


def start(layout, box, *args, task="2a2a2a2a"):
    return sandbox.start_box(layout, box.sid, task, "box_probe", *args)


def short(process) -> str:
    """The desktop's own name, without the station."""
    return process.desktop.split("\\")[1]


class Watch:
    """Polls the owner's desktop while a probe runs: was the message box shown, was F24 down?"""

    def __init__(self, title: str) -> None:
        user32 = ctypes.windll.user32
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        self.shown = self.key = False
        self._done = threading.Event()

        def poll() -> None:
            while not self._done.wait(0.02):
                window = user32.FindWindowW(None, title)
                self.shown = self.shown or bool(window and user32.IsWindowVisible(window))
                self.key = self.key or bool(user32.GetAsyncKeyState(0x87) & 0x8000)

        self._thread = threading.Thread(target=poll, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        self._thread.join(5)


def test_nothing_of_the_owners_desktop_is_within_reach_of_the_box(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")

    title = f"ghost test control {secrets.token_hex(4)}"
    watch = Watch(title)
    done = subprocess.run(
        [sys.executable, str(HERE / "box_probe.py"), "desktop", title],
        capture_output=True,
        text=True,
        timeout=60,
    )
    watch.stop()
    control = json.loads(done.stdout.splitlines()[-1])
    # the control: every try can succeed (a locked screen or an empty clipboard would not show it)
    assert control["screen"] and control["titles"] and control["foreground_seen"], control
    assert control["make_a_window"] and watch.shown and watch.key
    assert control["owner_station_rights"] and control["default_desktop_rights"]
    assert control["after_moving"] == {"moved": True, "screen": True, "titles": True}

    other = start(layout, real_box, "hold", task="2b2b2b2b")
    try:
        assert other.stdout.readline().strip() == b"READY"
        title = f"ghost test box {secrets.token_hex(4)}"
        watch = Watch(title)
        process = sandbox.start_box(
            layout, real_box.sid, "2a2a2a2a", "box_probe", "desktop", title, short(other)
        )
        try:
            answer = process.stdout.readline()
            assert answer, process.stderr.read().decode()[-2000:]
            inside = json.loads(answer)
        finally:
            process.close()
            watch.stop()
    finally:
        other.close()

    assert not inside["screen"] and not inside["titles"] and not inside["foreground_seen"], inside
    assert not inside["clipboard"]  # the control may see nothing either, if yours is empty
    assert not inside["make_a_window"]  # so it cannot take the foreground
    assert not watch.shown and not watch.key, "the box showed a window or sent a key"
    assert inside["owner_station_rights"] == [], inside
    assert inside["default_desktop_rights"] == [], inside
    assert inside["after_moving"] == {"moved": False, "screen": False, "titles": False}
    assert inside["other_desktops_opened"] == [False]  # one box, one desktop
    assert inside["ui_restrictions"] == 0xFF  # every one of JOB_OBJECT_UILIMIT_*


def test_the_desktop_goes_with_close_and_two_boxes_have_two(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    boxes = [start(layout, real_box, "hold", task=f"3{i}3{i}3{i}3{i}") for i in range(6)]
    try:
        assert all(b.stdout.readline().strip() == b"READY" for b in boxes)
        names = [short(b) for b in boxes]
        assert len(set(names)) == 6 and all(len(n) >= 40 for n in names)
        assert not any(b.desktop.lower().startswith("winsta0\\") for b in boxes)
        assert set(names) <= set(ghost_platform.box_desktops())
    finally:
        for b in boxes:
            b.close()
    assert not set(names) & set(ghost_platform.box_desktops())


def test_many_starts_one_after_the_other_leave_nothing(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    names = []
    for _ in range(100):  # the station's desktop heap is small: a leak would stop this
        process = start(layout, real_box, "hello")
        assert process.stdout.readline().strip() == b"hello"
        names.append(short(process))
        holder = process._holder
        process.close()
        assert holder.poll() is not None  # the helper that held the desktop has ended
    assert not set(names) & set(ghost_platform.box_desktops())


def test_a_start_that_fails_leaves_no_desktop(tmp_path, real_box, monkeypatch):
    layout = real_box.layout(tmp_path / "data")
    made = []
    original = ghost_platform._start_desktop

    def record(box_sid):
        holder, desktop = original(box_sid)
        made.append((holder, desktop.split("\\")[1]))
        return holder, desktop

    monkeypatch.setattr(ghost_platform, "_start_desktop", record)
    cap = sandbox.make_task_dir(layout, "4a4a4a4a")
    with pytest.raises(OSError):
        ghost_platform.start_in_appcontainer(
            layout.runtime / "no-such.exe", [], layout.runtime, {}, real_box.sid, [cap]
        )
    [(holder, name)] = made
    assert holder.poll() is not None and name not in ghost_platform.box_desktops()


def test_the_desktop_goes_when_the_host_is_killed(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    script = tmp_path / "host.py"
    script.write_text(
        f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
from real_box import SharedRuntime
from ghost import sandbox
layout = SharedRuntime(Path({str(layout.data_dir)!r}), Path({str(real_box.runtime)!r}))
box = sandbox.start_box(layout, {real_box.sid!r}, "5a5a5a5a", "box_probe", "hold")
box.stdout.readline()
print(box.desktop.split(chr(92))[1], flush=True)
time.sleep(120)
""",
        encoding="utf-8",
    )
    host = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    try:
        name = host.stdout.readline().strip()
        assert name in ghost_platform.box_desktops()
    finally:
        host.kill()  # no clean-up runs in the host
        host.wait(10)
    deadline = time.monotonic() + 15
    while name in ghost_platform.box_desktops() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert name not in ghost_platform.box_desktops()


def test_a_host_that_may_not_make_desktops_gets_no_box(tmp_path, real_box):
    """A host that runs in a job with user-interface restrictions of its own cannot make a desktop.
    That must stop the start with a reason, not start the box on the owner's desktop."""
    layout = real_box.layout(tmp_path / "data")
    script = tmp_path / "host.py"
    script.write_text(
        f"""
import ctypes, sys
from ctypes import wintypes
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
from real_box import SharedRuntime
from ghost import sandbox
layout = SharedRuntime(Path({str(layout.data_dir)!r}), Path({str(real_box.runtime)!r}))
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = wintypes.HANDLE
k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
job, flags = k.CreateJobObjectW(None, None), wintypes.DWORD(0xFF)
assert k.AssignProcessToJobObject(job, k.GetCurrentProcess())
assert k.SetInformationJobObject(job, 4, ctypes.byref(flags), 4)
try:
    sandbox.start_box(layout, {real_box.sid!r}, "6a6a6a6a", "box_probe", "hello").close()
    print("started")
except sandbox.SandboxError as e:
    print(e)
""",
        encoding="utf-8",
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=90)
    assert "hidden desktop could not be made" in done.stdout, done.stdout + done.stderr
