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
