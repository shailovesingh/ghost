"""Starting the box fails closed (A257): if its desktop or a restriction of its job cannot be set,
no process is started, the reason is said and nothing is left. Windows only; no box is made (the
start is stopped before or at `CreateProcessW`). The real box is in `tests/sandbox/`."""

import sys
import time

import pytest

from ghost import platform as ghost_platform
from ghost import sandbox

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer")

FAKE_SID = "S-1-15-2-1-2-3-4-5-6-7"


class Kernel32:
    """The launcher's kernel32, with one call made to fail and every job limit noted."""

    def __init__(self, real, refuse_class=None) -> None:
        self.real, self.refuse_class = real, refuse_class
        self.limits: dict[int, int] = {}  # job information class -> the first DWORD that was set
        self.started = 0

    def __getattr__(self, name):
        return getattr(self.real, name)

    def SetInformationJobObject(self, job, kind, data, size):
        if kind == self.refuse_class:
            return 0
        self.limits[kind] = data._obj.value if kind == 4 else 0
        return self.real.SetInformationJobObject(job, kind, data, size)

    def CreateProcessW(self, *args):
        self.started += 1
        return 0  # never a process: these tests are about what comes before


def launcher(monkeypatch, refuse_class=None):
    """Fakes kernel32 for the launcher and notes every desktop helper it starts."""
    k32, *rest = ghost_platform._box_libs()
    fake = Kernel32(k32, refuse_class)
    real_libs = ghost_platform._box_libs
    monkeypatch.setattr(ghost_platform, "_box_libs", lambda: (fake, *real_libs()[1:]))
    made = []
    start = ghost_platform._start_desktop

    def record(box_sid):
        holder, desktop = start(box_sid)
        made.append((holder, desktop))
        return holder, desktop

    monkeypatch.setattr(ghost_platform, "_start_desktop", record)
    return fake, made


def launch(tmp_path):
    return ghost_platform.start_in_appcontainer(tmp_path / "x.exe", [], tmp_path, {}, FAKE_SID)


def assert_released(made):
    for holder, desktop in made:
        assert holder.poll() is not None
        assert desktop.split("\\")[1] not in ghost_platform.box_desktops()


def test_a_desktop_that_cannot_be_made_means_nothing_starts(monkeypatch, tmp_path):
    fake, _ = launcher(monkeypatch)
    # a capability SID the helper cannot put in an access list
    monkeypatch.setattr(ghost_platform, "derive_capability_sid", lambda name: "not-a-sid")
    before = set(ghost_platform.box_desktops())
    with pytest.raises(OSError, match="hidden desktop could not be made"):
        launch(tmp_path)
    assert fake.started == 0 and set(ghost_platform.box_desktops()) <= before


@pytest.mark.parametrize(
    "refused, message", [(4, "user-interface restrictions"), (9, "SetInformationJobObject")]
)
def test_a_job_limit_that_cannot_be_set_means_nothing_starts(
    monkeypatch, tmp_path, refused, message
):
    fake, made = launcher(monkeypatch, refuse_class=refused)
    with pytest.raises(OSError, match=message):
        launch(tmp_path)
    assert fake.started == 0 and len(made) == 1
    assert_released(made)


def test_every_ui_restriction_and_the_desktop_are_set_before_the_start(monkeypatch, tmp_path):
    fake, made = launcher(monkeypatch)
    seen = {}
    fake.CreateProcessW = lambda *args: seen.update(desktop=args[8]._obj.StartupInfo.lpDesktop) or 0
    with pytest.raises(OSError, match="CreateProcessW"):  # the start itself fails here
        launch(tmp_path)
    assert fake.limits[4] == 0xFF  # all eight JOB_OBJECT_UILIMIT_*
    [(_, desktop)] = made
    assert seen["desktop"] == desktop and not desktop.lower().startswith("winsta0\\")
    assert len(desktop.split("\\")[1]) >= 40  # not to be guessed
    assert_released(made)


def _hold_desktop(name, box_sid, access):  # its source stands in for the helper's: it hangs
    import time

    time.sleep(60)


def test_a_helper_that_hangs_is_ended_and_nothing_starts(monkeypatch, tmp_path):
    monkeypatch.setattr(ghost_platform, "_hold_desktop", _hold_desktop)
    monkeypatch.setattr(ghost_platform, "_DESKTOP_START_S", 1)
    fake, _ = launcher(monkeypatch)
    started = time.monotonic()
    with pytest.raises(OSError, match="the helper said nothing"):
        launch(tmp_path)
    assert fake.started == 0 and time.monotonic() - started < 30


def test_the_reason_reaches_the_caller_of_the_box(monkeypatch, tmp_path):
    def refuse(box_sid):
        raise OSError("the box's hidden desktop could not be made: made-up reason")

    monkeypatch.setattr(ghost_platform, "_start_desktop", refuse)
    with pytest.raises(sandbox.SandboxError, match="could not be started.*made-up reason"):
        sandbox.start_box(sandbox.BoxLayout(tmp_path), FAKE_SID, "0a0a0a0a")
