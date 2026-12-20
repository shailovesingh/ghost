"""The Stop key, Ctrl+Alt+End (plan section 6). The tests that register it with Windows are
`-m desktop`: they take the key for a moment and always give it back, and two test runs at the
same time would find it taken."""

import sys
import threading
import time

import pytest

from ghost.platform import STOP_KEY, StopHotkey, register_stop_hotkey


def test_off_windows_there_is_no_stop_key_and_the_note_says_so(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    key = register_stop_hotkey(lambda: None)
    assert not key.active and "only on Windows" in key.note
    key.close()  # nothing to give back


def test_a_key_that_was_never_registered_closes_quietly():
    StopHotkey().close()


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def _post_hotkey(key: StopHotkey) -> None:
    """What Windows posts when the combination is pressed (no real key is pressed)."""
    import ctypes

    from ghost.platform import _HOTKEY_ID, _WM_HOTKEY

    assert ctypes.windll.user32.PostThreadMessageW(key.thread_id, _WM_HOTKEY, _HOTKEY_ID, 0)


@pytest.mark.desktop
@windows_only
def test_register_receive_and_release():
    got = threading.Event()
    key = register_stop_hotkey(got.set)
    try:
        assert key.active, key.note
        _post_hotkey(key)
        assert got.wait(2)
    finally:
        key.close()
    assert not key.active
    again = register_stop_hotkey(lambda: None)  # it was released: it can be taken again
    try:
        assert again.active, again.note
    finally:
        again.close()


@pytest.mark.desktop
@windows_only
def test_a_key_that_is_already_taken_says_so_and_the_first_still_works():
    got = threading.Event()
    first = register_stop_hotkey(got.set)
    try:
        assert first.active, first.note
        second = register_stop_hotkey(lambda: None)
        try:
            assert not second.active and "already used by another program" in second.note
        finally:
            second.close()
        _post_hotkey(first)
        assert got.wait(2)
    finally:
        first.close()


@pytest.mark.desktop
@windows_only
def test_a_handler_that_fails_does_not_end_the_listener():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    key = register_stop_hotkey(flaky)
    try:
        assert key.active, key.note
        _post_hotkey(key)
        _post_hotkey(key)
        deadline = time.monotonic() + 2
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(calls) == 2
    finally:
        key.close()


@pytest.mark.desktop
@windows_only
def test_the_real_key_combination_reaches_ghost():
    """Presses Ctrl+Alt+End for real, but only if Ghost holds the key (Windows then takes the
    combination for itself and no program sees it). Takes a fraction of a second."""
    import ctypes

    got = threading.Event()
    key = register_stop_hotkey(got.set)
    try:
        if not key.active:
            pytest.skip(f"the key is not ours to test with: {key.note}")
        keybd = ctypes.windll.user32.keybd_event
        VK_CONTROL, VK_MENU, VK_END, UP = 0x11, 0x12, 0x23, 0x2
        for vk in (VK_CONTROL, VK_MENU, VK_END):
            keybd(vk, 0, 0, 0)
        for vk in (VK_END, VK_MENU, VK_CONTROL):
            keybd(vk, 0, UP, 0)
        assert got.wait(2), f"{STOP_KEY} did not arrive"
    finally:
        key.close()


def test_close_posts_quit_only_to_a_thread_that_is_still_alive(monkeypatch):
    """A84: a thread id belongs to a thread only while it lives. After a failed registration the
    thread has ended, and Windows may have given its id to a thread of another program."""
    import ctypes
    from types import SimpleNamespace

    posted, release = [], threading.Event()

    class User32:
        def PostThreadMessageW(self, thread_id, message, wparam, lparam):
            posted.append(thread_id)
            release.set()  # the live thread ends when it is told to quit
            return 1

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=User32()), raising=False)

    ended = threading.Thread(target=lambda: None)
    ended.start()
    ended.join()
    key = StopHotkey()
    key._thread, key.thread_id = ended, 4242
    key.close()
    assert posted == []  # nothing is posted to an id that may belong to another program

    alive = threading.Thread(target=release.wait)
    alive.start()
    key = StopHotkey()
    key._thread, key.thread_id = alive, 4243
    key.close()
    assert posted == [4243] and not alive.is_alive()
