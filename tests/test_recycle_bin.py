"""The real Recycle Bin (9e, D81), opt-in: `uv run pytest -m bin`, Windows.

The bin is the owner's. Only made-up files in tmp_path go into it, each comes back by its exact
path, nothing else in it is read by name, and every test checks that it holds as many items
afterwards as before."""

import ctypes
import os
import sys
import uuid

import pytest

from ghost import platform as ghost_platform
from ghost import undo

pytestmark = [
    pytest.mark.bin,
    pytest.mark.skipif(sys.platform != "win32", reason="the Recycle Bin of Windows"),
]


def items_in_bin(path) -> int:
    """How many items the bin of `path`'s drive holds. A number only."""

    class Info(ctypes.Structure):
        _pack_ = 8
        _fields_ = [("cb", ctypes.c_uint32), ("size", ctypes.c_int64), ("items", ctypes.c_int64)]

    info = Info()
    info.cb = ctypes.sizeof(info)
    drive = os.path.splitdrive(str(path))[0] + "\\"
    assert ctypes.windll.shell32.SHQueryRecycleBinW(drive, ctypes.byref(info)) == 0
    return info.items


@pytest.fixture(autouse=True)
def as_before(tmp_path):
    before = items_in_bin(tmp_path)
    yield
    assert items_in_bin(tmp_path) == before


def made(folder, name="ghost test", text="made up"):
    # characters that a command line or a shell would read as something else
    path = folder / f"{name} {uuid.uuid4().hex} & (x) %TEMP% ^ ' ; $y.txt"
    path.write_text(text)
    return path


def test_a_file_goes_to_the_bin_under_its_name_and_comes_back(env):
    path = made(env.root)
    item = None
    try:
        obs = env.run("fs.trash", {"path": str(path)}, task_id="ab12cd34")
        assert obs.ok and obs.verified, obs.error
        ((_, (entry,)),) = undo.load(env.data, "ab12cd34")[0]
        item = entry.item
        assert not path.exists() and ghost_platform.bin_record(item) == str(path)
        obs = env.run("undo.apply", {"task": "ab12cd34"})
        assert obs.ok and obs.verified, obs.error
        assert path.read_text() == "made up" and not os.path.lexists(item)
    finally:
        if item and os.path.lexists(item):
            ghost_platform.restore_from_bin(item, str(path))


def test_the_helper_refuses_when_windows_does_not_mean_to_use_the_bin(env, monkeypatch):
    path = made(env.root)
    # without FOF_ALLOWUNDO and FOFX_RECYCLEONDELETE Windows means to delete for good
    monkeypatch.setattr(ghost_platform, "_RECYCLE_FLAGS", 0x4 | 0x10 | 0x400 | 0x100000)
    with pytest.raises(ghost_platform.RecycleRefused, match="for good"):
        ghost_platform.recycle(str(path))
    assert path.exists()


def test_a_helper_that_gives_no_answer_in_time_is_ended_and_nothing_is_deleted(env):
    path = made(env.root)
    with pytest.raises(ghost_platform.RecycleRefused):
        ghost_platform.recycle(str(path), timeout=0.001)
    assert path.exists()


def test_a_file_that_is_open_elsewhere_stays(env):
    path = made(env.root)
    with open(path, "rb"), pytest.raises(ghost_platform.RecycleRefused):
        ghost_platform.recycle(str(path))
    assert path.exists()


def test_the_bin_of_this_drive_can_be_read(env):
    path = made(env.root)
    assert ghost_platform.recycle_refusal(str(path), path.stat().st_size) is None


def test_a_helper_that_is_not_in_its_job_is_ended(env, monkeypatch):  # A286
    from ctypes import wintypes

    real, *others = ghost_platform._box_libs()
    real.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    ended = []

    def end(process, code):
        ended.append(real.TerminateProcess(process, code))
        return ended[-1]

    def no_job(job, process):
        return 0

    class Kernel:
        TerminateProcess = staticmethod(end)
        AssignProcessToJobObject = staticmethod(no_job)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(ghost_platform, "_box_libs", lambda: (Kernel(), *others))
    path = made(env.root)
    with pytest.raises(ghost_platform.RecycleRefused, match="could not be limited"):
        ghost_platform.recycle(str(path))
    assert path.exists() and ended and ended[0]
