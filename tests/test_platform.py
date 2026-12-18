import sys

import pytest

from ghost.platform import detect_platform, linux_session

LINUX = "Linux version 6.8.0-50-generic (buildd@ubuntu)"
WSL = "Linux version 5.15.167.4-microsoft-standard-WSL2"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}, "wayland"),
        ({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}, "x11"),
        ({"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, "wayland"),  # XWayland app
        ({"DISPLAY": ":0"}, "x11"),
        ({"XDG_SESSION_TYPE": "tty"}, "tty"),
        ({}, "headless"),
    ],
)
def test_linux_session(env, expected):
    assert linux_session(env) == expected


def test_ubuntu_gnome_wayland_gets_gnome_adapter():
    env = {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
    p = detect_platform(env=env, sys_platform="linux", proc_version=LINUX)
    assert (p.os, p.session, p.is_wsl) == ("linux", "wayland", False)
    assert p.desktop_adapter == "gnome_wayland"


def test_kde_wayland_not_supported_yet():
    env = {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE"}
    p = detect_platform(env=env, sys_platform="linux", proc_version=LINUX)
    assert p.desktop_adapter is None
    assert "not supported" in p.desktop_note


def test_wsl_has_no_desktop_adapter():
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}  # WSLg sets both
    p = detect_platform(env=env, sys_platform="linux", proc_version=WSL)
    assert p.is_wsl
    assert p.desktop_adapter is None


def test_headless_linux():
    p = detect_platform(env={}, sys_platform="linux", proc_version=LINUX)
    assert p.session == "headless"
    assert p.desktop_adapter is None


def test_windows_without_monitor_query():
    p = detect_platform(env={}, sys_platform="win32", query_monitors=False)
    assert (p.os, p.session, p.desktop_adapter) == ("windows", "windows", "windows")
    assert p.monitors is None


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows monitor query")
def test_real_windows_monitors_are_physical_pixels():
    import ctypes

    p = detect_platform()
    assert p.monitors, "expected at least one monitor"
    primary = next(m for m in p.monitors if m.primary)
    assert primary.scale >= 1.0
    # Once the process is DPI aware, Windows stops virtualizing sizes:
    # the primary screen width must match what we report.
    assert ctypes.windll.user32.GetSystemMetrics(0) == primary.width


# --- Phase 1b: DPI helpers, the console check, the process chain -----------------------------


def test_ensure_dpi_awareness_makes_the_process_per_monitor_aware():
    import sys

    from ghost.platform import dpi_awareness, ensure_dpi_awareness

    ensure_dpi_awareness()
    ensure_dpi_awareness()  # idempotent
    assert dpi_awareness() == ("per-monitor" if sys.platform == "win32" else "not-applicable")


def test_process_chain_contains_this_process_and_its_parent():
    import os

    from ghost.platform import process_chain

    chain = process_chain()
    assert os.getpid() in chain and os.getppid() in chain


def test_process_chain_of_an_unknown_pid_is_just_itself():
    from ghost.platform import process_chain

    assert process_chain(2_000_000_000) == frozenset({2_000_000_000})


def test_linux_parent_parses_proc_stat_with_awkward_names(monkeypatch):
    from ghost import platform as p

    monkeypatch.setattr(p, "_read_text", lambda path: "123 (my (weird) name) S 77 123 123 0 -1")
    assert p._linux_parent(123) == 77
    monkeypatch.setattr(p, "_read_text", lambda path: "")
    assert p._linux_parent(123) is None


def test_process_chain_walks_a_simulated_linux_tree(monkeypatch):
    from ghost import platform as p

    tree = {10: 9, 9: 5, 5: 1, 1: 0}
    monkeypatch.setattr(p.sys, "platform", "linux")
    monkeypatch.setattr(p, "_linux_parent", tree.get)
    assert p.process_chain(10) == frozenset({10, 9, 5, 1})
    tree[1] = 10  # a pid-reuse cycle must terminate
    assert p.process_chain(10) == frozenset({10, 9, 5, 1})


def test_stdin_is_console_off_windows_uses_isatty(monkeypatch):
    import io

    from ghost import platform as p

    monkeypatch.setattr(p.sys, "platform", "linux")

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(p.sys, "stdin", Tty())
    assert p.stdin_is_console() is True
    monkeypatch.setattr(p.sys, "stdin", io.StringIO())
    assert p.stdin_is_console() is False
    monkeypatch.setattr(p.sys, "stdin", None)
    assert p.stdin_is_console() is False


def test_flush_console_input_does_nothing_when_stdin_is_not_a_console(monkeypatch):
    """There is no type-ahead to discard on a pipe or file, and nothing may be touched."""
    from ghost import platform as p

    monkeypatch.setattr(p, "stdin_is_console", lambda: False)
    assert p.flush_console_input() is None


def test_flush_console_input_off_windows_discards_pending_input_with_termios(monkeypatch):
    import types

    from ghost import platform as p

    calls = []

    class TermiosError(Exception):
        pass

    def tcflush(fd, queue):
        if fd == 99:
            raise TermiosError("not a tty")
        calls.append((fd, queue))

    fake = types.SimpleNamespace(tcflush=tcflush, TCIFLUSH=0, error=TermiosError)
    monkeypatch.setitem(sys.modules, "termios", fake)
    monkeypatch.setattr(p.sys, "platform", "linux")
    monkeypatch.setattr(p, "stdin_is_console", lambda: True)
    monkeypatch.setattr(p.sys, "stdin", types.SimpleNamespace(fileno=lambda: 7))
    p.flush_console_input()
    assert calls == [(7, 0)]
    monkeypatch.setattr(p.sys, "stdin", types.SimpleNamespace(fileno=lambda: 99))
    with pytest.raises(OSError, match="not a tty"):
        p.flush_console_input()
