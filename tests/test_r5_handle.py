"""R5 (Phase 8a): after a file is opened, ask the OS where the handle really is, and compare it with
the path the policy checked. A folder swapped for a junction between the check and the open is
caught with nothing read; a move's source is pinned by a handle across the rename.

The portable tests fake the OS's answer (`final_path`, `watch_path`) so they also run on Linux; the
junction tests use real junctions and run on Windows only."""

import os
import sys
from pathlib import Path

import pytest

from ghost.security.paths import PathDenied, confirm_final
from ghost.tools import filesystem as fs_mod

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs junctions and handles")


def read(env, path):
    return env.run("fs.read_text", {"path": str(path)})


def move(env, src, dst):
    return env.run("fs.move", {"src": str(src), "dst": str(dst)})


# --- the comparison -------------------------------------------------------------------------


@windows_only
def test_the_same_path_in_another_case_is_the_same_place():
    """Windows folds case; Linux does not (`normcase` is the identity there), so this is
    Windows-only (A136)."""
    confirm_final(str(Path("C:/A/b.txt")).upper(), Path("C:/a/B.TXT"))


def test_the_same_path_is_the_same_place_on_any_os(tmp_path):
    confirm_final(str(tmp_path / "a" / "b.txt"), tmp_path / "a" / "b.txt")


def test_another_path_is_refused(tmp_path):
    with pytest.raises(PathDenied, match="not the one that was checked"):
        confirm_final(str(tmp_path / "x"), tmp_path / "y")


# --- the read, with the OS's answer faked ---------------------------------------------------


def test_a_handle_that_is_not_the_checked_path_reads_nothing(env, monkeypatch):
    target = env.root / "a.txt"
    target.write_text("THE TEXT")
    monkeypatch.setattr(fs_mod, "final_path", lambda fd: str(env.outside / "a.txt"))
    obs = read(env, target)
    assert obs.status == "denied" and not obs.ok
    assert "THE TEXT" not in obs.model_dump_json() and "changed" in obs.error
    assert env.rows()[-1]["status"] == "denied"


def test_a_handle_that_is_the_checked_path_reads_as_before(env, monkeypatch):
    target = env.root / "a.txt"
    target.write_text("THE TEXT")
    monkeypatch.setattr(fs_mod, "final_path", lambda fd: str(target))
    obs = read(env, target)
    assert obs.ok and obs.data["text"] == "THE TEXT"


def test_where_the_os_cannot_say_yet_the_read_still_works(env, monkeypatch):
    """Linux until Phase 1c: `final_path` raises NotImplementedError and the check is skipped."""
    target = env.root / "a.txt"
    target.write_text("THE TEXT")

    def not_yet(fd):
        raise NotImplementedError

    monkeypatch.setattr(fs_mod, "final_path", not_yet)
    assert read(env, target).data["text"] == "THE TEXT"


def test_an_error_from_the_os_is_not_taken_for_a_yes(env, monkeypatch):
    target = env.root / "a.txt"
    target.write_text("THE TEXT")

    def broken(fd):
        raise OSError(5, "no")

    monkeypatch.setattr(fs_mod, "final_path", broken)
    obs = read(env, target)
    assert not obs.ok and "THE TEXT" not in obs.model_dump_json()


# --- the move, with the OS's answers faked --------------------------------------------------


class FakePin:
    def __init__(self, before, after):
        self.answers = [before, after]

    def where(self):
        return str(self.answers.pop(0))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_a_move_whose_source_handle_is_elsewhere_moves_nothing(env, monkeypatch):
    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(
        fs_mod, "watch_path", lambda p: FakePin(env.outside / "a.txt", env.root / "b.txt")
    )
    obs = move(env, env.root / "a.txt", env.root / "b.txt")
    assert obs.status == "denied"
    assert (env.root / "a.txt").exists() and not (env.root / "b.txt").exists()


def test_a_move_whose_item_ended_up_elsewhere_is_reported_and_never_ok(env, monkeypatch):
    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(
        fs_mod, "watch_path", lambda p: FakePin(env.root / "a.txt", env.outside / "z.txt")
    )
    obs = move(env, env.root / "a.txt", env.root / "b.txt")
    assert obs.status == "denied" and not obs.ok and "not the one that was approved" in obs.error
    assert obs.data["dst"].endswith("b.txt")  # the audit shows where the rename went


def test_a_rename_that_left_the_handle_at_the_source_is_not_a_success(env, monkeypatch):
    """A141: after a rename that returned without an error, "still at the source" would mean the
    rename moved some other item. Only the destination is the approved place."""
    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(
        fs_mod, "watch_path", lambda p: FakePin(env.root / "a.txt", env.root / "a.txt")
    )
    obs = move(env, env.root / "a.txt", env.root / "b.txt")
    assert obs.status == "denied" and not obs.ok and "not the one that was approved" in obs.error


def test_a_move_as_approved_is_unchanged(env, monkeypatch):
    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(
        fs_mod, "watch_path", lambda p: FakePin(env.root / "a.txt", env.root / "b.txt")
    )
    assert move(env, env.root / "a.txt", env.root / "b.txt").ok


def test_where_the_os_cannot_say_yet_the_move_still_works(env, monkeypatch):
    def not_yet(path):
        raise NotImplementedError

    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(fs_mod, "watch_path", not_yet)
    assert move(env, env.root / "a.txt", env.root / "b.txt").ok


def test_a_source_that_cannot_be_opened_is_a_move_error_not_a_yes(env, monkeypatch):
    def refused(path):
        raise OSError(5, "access denied")

    (env.root / "a.txt").write_text("x")
    monkeypatch.setattr(fs_mod, "watch_path", refused)
    obs = move(env, env.root / "a.txt", env.root / "b.txt")
    assert not obs.ok and (env.root / "a.txt").exists()


# --- real handles and real junctions (Windows) ----------------------------------------------


def _swap_for_junction(folder: Path, target: Path) -> None:
    import _winapi

    folder.rename(folder.with_name(folder.name + "_old"))
    _winapi.CreateJunction(str(target), str(folder))


@windows_only
@pytest.mark.parametrize("where_to", ["inside", "outside"])
def test_a_folder_swapped_for_a_junction_after_the_check_reads_nothing(env, monkeypatch, where_to):
    sub = env.root / "sub"
    sub.mkdir()
    (sub / "f.txt").write_text("APPROVED TEXT")
    other = env.root / "other" if where_to == "inside" else env.outside / "other"
    other.mkdir()
    (other / "f.txt").write_text("SWAPPED-IN TEXT")
    real_open = open

    def swap_then_open(*a, **kw):
        _swap_for_junction(sub, other)  # between the check and the open
        return real_open(*a, **kw)

    monkeypatch.setattr(fs_mod, "open", swap_then_open, raising=False)
    obs = read(env, sub / "f.txt")
    assert obs.status == "denied" and "SWAPPED-IN TEXT" not in obs.model_dump_json()
    assert "APPROVED TEXT" not in obs.model_dump_json()


@windows_only
def test_a_normal_read_through_the_real_os_is_unchanged(env):
    (env.root / "f.txt").write_text("plain")
    assert read(env, env.root / "f.txt").data["text"] == "plain"


@windows_only
def test_a_source_folder_swapped_for_a_junction_after_the_check_moves_nothing(env, monkeypatch):
    sub = env.root / "sub"
    sub.mkdir()
    (sub / "f.txt").write_text("x")
    other = env.root / "other"
    other.mkdir()
    (other / "f.txt").write_text("y")
    real_watch = fs_mod.watch_path

    def swap_then_watch(path):
        _swap_for_junction(sub, other)
        return real_watch(path)

    monkeypatch.setattr(fs_mod, "watch_path", swap_then_watch)
    obs = move(env, sub / "f.txt", env.root / "moved.txt")
    assert obs.status == "denied"
    assert (other / "f.txt").read_text() == "y" and not (env.root / "moved.txt").exists()


@windows_only
def test_an_item_replaced_just_before_the_rename_is_noticed(env, monkeypatch):
    """The handle follows the original item when it is renamed away: after the rename it is not at
    `dst`, so the other file that was moved there is reported, not called a success."""
    (env.root / "a.txt").write_text("original")
    real_rename = os.rename

    def swap_then_rename(src, dst):
        real_rename(src, str(src) + ".old")  # the original is renamed away ...
        Path(src).write_text("planted")  # ... and another file takes its name
        real_rename(src, dst)

    monkeypatch.setattr(fs_mod.os, "rename", swap_then_rename)
    obs = move(env, env.root / "a.txt", env.root / "b.txt")
    assert obs.status == "denied" and "not the one that was approved" in obs.error


@windows_only
def test_while_the_source_is_pinned_windows_refuses_to_rename_any_folder_above_it(tmp_path):
    """The rule the R5 move check rests on (A141): no ancestor of the pinned source can be swapped
    for a junction between the check and the rename, so only the item's own name can change (which
    the check after the rename sees). If a future Windows or file system stops refusing, this fails
    and the design needs a new look."""
    from ghost.platform import watch_path

    (tmp_path / "up" / "mid").mkdir(parents=True)
    target = tmp_path / "up" / "mid" / "a.txt"
    target.write_text("x")
    with watch_path(str(target)):
        with pytest.raises(PermissionError):
            os.rename(tmp_path / "up" / "mid", tmp_path / "up" / "mid2")
        with pytest.raises(PermissionError):
            os.rename(tmp_path / "up", tmp_path / "up2")
    os.rename(tmp_path / "up", tmp_path / "up2")  # released: now it works


@windows_only
def test_a_folder_is_moved_while_its_handle_is_held(env):
    (env.root / "d").mkdir()
    (env.root / "d" / "f.txt").write_text("x")
    obs = move(env, env.root / "d", env.root / "e")
    assert obs.ok and obs.verified is True and (env.root / "e" / "f.txt").exists()


@windows_only
def test_the_handle_is_closed_after_the_move(env):
    """A source that is still held open would block the next rename or a delete."""
    (env.root / "a.txt").write_text("x")
    assert move(env, env.root / "a.txt", env.root / "b.txt").ok
    os.rename(env.root / "b.txt", env.root / "c.txt")
    (env.root / "c.txt").unlink()
