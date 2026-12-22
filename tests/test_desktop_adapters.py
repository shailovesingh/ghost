"""Adapter plumbing: key-syntax escaping, references, the factory and the unsupported adapter."""

import itertools
import sys

import pytest

from ghost.platform import detect_platform
from ghost.tools.base import ToolError
from ghost.tools.desktop import DesktopAdapter, Rect, adapter_for, clip, monitor_at
from ghost.tools.desktop import get_adapter as real_get_adapter
from ghost.tools.desktop.unsupported import METHODS, UnsupportedAdapter
from ghost.tools.desktop.windows import (
    chunks,
    element_ref,
    escape_sendkeys,
    normalise_newlines,
    parse_element_ref,
    parse_window_ref,
    window_ref,
)

# --- key-syntax escaping --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "escaped"),
    [
        ("hello world", "hello world"),
        ("{Win}r", "{{}Win{}}r"),
        ("{{", "{{}{{}"),
        ("}", "{}}"),
        ("{}", "{{}{}}"),
        ("+^%~", "+^%~"),
        ("(a)", "(a)"),
        ("a\nb", "a{Enter}b"),
        ("", ""),
    ],
)
def test_escape_sendkeys(text, escaped):
    assert escape_sendkeys(text) == escaped


ADVERSARIAL = [
    "{Win}r",
    "{Ctrl}a{Delete}",
    "{Ctrl}(AB)",
    "{Alt}{F4}",
    "{a 3}",
    "{Enter}",
    "{{}",
    "{}}",
    "{}",
    "{ }",
    "}{",
    "+^%~",
    "(abc)",
    "{Shift}(1)",
    "{Win}{Win}",
    "{{{{}}}}",
    "ünïcödé € 日本語",
    "a{b}c{d",
]


@pytest.fixture
def sendkeys_log(monkeypatch):
    """The real library parser, with the two functions that would send input replaced by
    recorders. Nothing is typed: this checks what SendKeys *would* send for our escaped text."""
    if sys.platform != "win32":
        pytest.skip("uiautomation is Windows-only")
    from ghost.platform import ensure_dpi_awareness

    ensure_dpi_awareness()
    import uiautomation.uiautomation as lib

    log = {"chars": [], "keys": []}
    monkeypatch.setattr(lib, "SendUnicodeChar", lambda ch, charMode=True: log["chars"].append(ch))
    monkeypatch.setattr(lib, "keybd_event", lambda *args: log["keys"].append(args[0]))
    monkeypatch.setattr(lib.time, "sleep", lambda s: None)
    return log, lib


@pytest.mark.parametrize("text", ADVERSARIAL)
def test_escaped_text_reaches_sendkeys_as_literal_characters(sendkeys_log, text):
    log, lib = sendkeys_log
    lib.SendKeys(escape_sendkeys(text), interval=0, waitTime=0)
    assert "".join(log["chars"]) == text
    assert log["keys"] == []  # no key press at all: nothing like Win+R


def test_every_short_string_over_the_syntax_characters_types_literally(sendkeys_log):
    log, lib = sendkeys_log
    for n in range(1, 5):
        for combo in itertools.product("{}()+^%~ a", repeat=n):
            text = "".join(combo)
            log["chars"].clear()
            lib.SendKeys(escape_sendkeys(text), interval=0, waitTime=0)
            assert "".join(log["chars"]) == text, text
    assert log["keys"] == []


def test_a_newline_is_the_enter_key_and_nothing_else(sendkeys_log):
    log, lib = sendkeys_log
    lib.SendKeys(escape_sendkeys("a\nb"), interval=0, waitTime=0)
    assert "".join(log["chars"]) == "ab" and len(log["keys"]) == 2  # Enter down and up
    assert len(set(log["keys"])) == 1


def test_unescaped_text_would_have_pressed_keys(sendkeys_log):
    """The control for the tests above: without escaping, the syntax is real."""
    log, lib = sendkeys_log
    lib.SendKeys("{Win}r", interval=0, waitTime=0)
    assert 0x5B in log["keys"]  # VK_LWIN went down: this is Win+R


def test_chunks_cover_the_text_in_32_character_pieces():
    parts = list(chunks("x" * 70))
    assert [len(p) for p in parts] == [32, 32, 6] and "".join(parts) == "x" * 70
    assert list(chunks("")) == []


def test_normalise_newlines():
    assert normalise_newlines("a\r\nb\rc\nd") == "a\nb\nc\nd"


# --- references -----------------------------------------------------------------------------


def test_reference_round_trip():
    assert parse_window_ref(window_ref(3082194)) == 3082194
    ref = element_ref(525666, [42, 525666, -2147483647])
    assert ref == "e:525666:42.525666.-2147483647"
    assert parse_element_ref(ref) == (525666, "42.525666.-2147483647")


@pytest.mark.parametrize("bad", ["", "w:", "w:x", "e:1:2", "w:1 ", "w:-1", "w:1;2"])
def test_bad_window_refs_are_rejected(bad):
    with pytest.raises(ToolError, match="invalid window reference"):
        parse_window_ref(bad)


@pytest.mark.parametrize("bad", ["", "e:1", "e:1:", "e:x:1", "w:1", "e:1:1..2", "e:1:1.a"])
def test_bad_element_refs_are_rejected(bad):
    with pytest.raises(ToolError, match="invalid element reference"):
        parse_element_ref(bad)


# --- models ---------------------------------------------------------------------------------


def test_rect_geometry_and_monitor_lookup():
    r = Rect(left=10, top=20, right=110, bottom=70)
    assert (r.width, r.height, r.centre, r.empty) == (100, 50, (60, 45), False)
    assert Rect(left=0, top=0, right=0, bottom=5).empty
    from fake_desktop import MONITOR

    assert monitor_at(0, 0, [MONITOR]) == 0
    assert monitor_at(1919, 1079, [MONITOR]) == 0
    assert monitor_at(1920, 0, [MONITOR]) is None
    assert monitor_at(-32000, -32000, [MONITOR]) is None


def test_clip_caps_untrusted_text():
    assert clip("short") == "short"
    assert len(clip("x" * 500)) == 200 and clip("x" * 500).endswith("…")


# --- the factory and the unsupported adapter -----------------------------------------------


def _info(sys_platform, **env):
    return detect_platform(
        env=env, sys_platform=sys_platform, proc_version="", query_monitors=False
    )


@pytest.mark.parametrize(
    ("info", "needle"),
    [
        (_info("linux", XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="GNOME"), "GNOME/Wayland"),
        (_info("linux", XDG_SESSION_TYPE="x11", DISPLAY=":0"), "not supported yet"),
        (_info("linux"), "no graphical session"),
        (_info("linux", WSL_DISTRO_NAME="Ubuntu", DISPLAY=":0"), "WSL"),
        (_info("darwin"), "macos"),
    ],
)
def test_other_platforms_get_the_unsupported_adapter_with_a_clear_message(info, needle):
    adapter = adapter_for(info)
    assert isinstance(adapter, UnsupportedAdapter)
    for method in ("monitors", "windows", "foreground"):
        with pytest.raises(ToolError, match="desktop tools need Phase 1c on this platform") as e:
            getattr(adapter, method)()
        assert needle in str(e.value)


def test_windows_gets_the_windows_adapter(monkeypatch):
    sentinel = object()
    monkeypatch.setattr("ghost.tools.desktop.windows.WindowsAdapter", lambda: sentinel)
    assert adapter_for(_info("win32")) is sentinel


def test_get_adapter_is_chosen_once(monkeypatch):
    calls = []

    def fake_detect(**kw):
        calls.append(kw)
        return _info("linux")

    monkeypatch.setattr("ghost.tools.desktop.detect_platform", fake_detect)
    real_get_adapter.cache_clear()
    try:
        assert real_get_adapter() is real_get_adapter()
        assert len(calls) == 1 and calls[0] == {"query_monitors": False}
    finally:
        real_get_adapter.cache_clear()


def test_unsupported_adapter_covers_the_whole_protocol():
    public = {n for n in dir(DesktopAdapter) if not n.startswith("_")}
    assert public == set(METHODS)
    adapter = UnsupportedAdapter("why")
    for name in METHODS:
        with pytest.raises(ToolError, match="why"):
            getattr(adapter, name)()
    with pytest.raises(AttributeError):
        adapter.not_a_method  # noqa: B018


def test_the_windows_module_imports_where_ctypes_has_no_win32_support():
    """The core must import and unit-test on Linux. Simulate it: remove what only Windows' ctypes
    has, then import windows.py and use its pure helpers."""
    import subprocess

    code = (
        "import ctypes\n"
        "for name in ('windll', 'WinDLL', 'WINFUNCTYPE', 'oledll', 'OleDLL'):\n"
        "    if hasattr(ctypes, name): delattr(ctypes, name)\n"
        "import sys\n"
        "from ghost.tools.desktop.windows import escape_sendkeys, parse_window_ref\n"
        "assert 'uiautomation' not in sys.modules and 'mss' not in sys.modules\n"
        "assert escape_sendkeys('{Win}r') == '{{}Win{}}r' and parse_window_ref('w:5') == 5\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout.strip() == "ok", done.stderr


# --- WindowsAdapter logic that needs no desktop (a stub stands in for the Win32 layer) ------


def _bare_adapter(**w):
    """A WindowsAdapter without __init__ (no uiautomation, no DPI change) and a stub `_w`."""
    from types import SimpleNamespace

    from ghost.tools.desktop.windows import WindowsAdapter

    adapter = object.__new__(WindowsAdapter)
    adapter._w = SimpleNamespace(**w)
    return adapter


def test_process_names_are_never_cached_because_pids_are_reused():
    names = iter(["notepad", "cmd", "powershell"])
    adapter = _bare_adapter(process_name=lambda pid: next(names))
    assert [adapter._process_name(4242) for _ in range(3)] == ["notepad", "cmd", "powershell"]


def test_click_looks_at_the_checked_point_once_more_and_refuses_if_it_changed():
    from fake_desktop import make_element

    target = make_element(ref="e:1:42.1")
    clicks = []
    adapter = _bare_adapter(click_at=lambda x, y: clicks.append((x, y)))
    adapter.element_at = lambda x, y: make_element(ref="e:9:1.1")  # something else is there now
    with pytest.raises(ToolError, match="changed; not clicking"):
        adapter.click(target.ref, 5, 6)
    assert clicks == []
    adapter.element_at = lambda x, y: make_element(ref="e:1:42.2", ancestor_refs=[target.ref])
    adapter.click(target.ref, 5, 6)  # a descendant of the target is fine
    assert clicks == [(5, 6)]
    adapter.element_at = lambda x, y: None
    with pytest.raises(ToolError):
        adapter.click(target.ref, 7, 8)
    assert clicks == [(5, 6)]


def test_owned_top_level_windows_are_not_walked_into():
    from types import SimpleNamespace

    class Child:
        def __init__(self, handle):
            self.NativeWindowHandle = handle

    top_level = {900}  # handle 900 is another top-level window; 500 is an ordinary child
    adapter = _bare_adapter(is_top_level=lambda h: h in top_level)
    kids = [Child(0), Child(500), Child(900), Child(100)]
    control = SimpleNamespace(GetChildren=lambda: kids)
    kept, owned = adapter._children(control, 100)
    assert [c.NativeWindowHandle for c in kept] == [0, 500, 100]
    assert owned == [900]  # reported, so ui_tree can show a stub for it


def test_an_owned_window_stub_has_only_a_type_and_a_reference():
    adapter = _bare_adapter()
    stub = adapter._owned_stub(100, 900, 2)
    assert stub.owned_window == "w:900" and stub.window_ref == "w:100" and stub.depth == 2
    assert (stub.ref, stub.name, stub.value, stub.process_name) == ("", "", None, "")
    assert stub.control_type == "Window" and stub.rect.empty and not stub.patterns


def test_ancestor_classes_run_from_the_top_level_window_down_to_the_element():
    from types import SimpleNamespace

    top = SimpleNamespace(ClassName="#32770", NativeWindowHandle=100, GetParentControl=lambda: None)
    band = SimpleNamespace(
        ClassName="Address Band Root", NativeWindowHandle=0, GetParentControl=lambda: top
    )
    leaf = SimpleNamespace(
        ClassName="ToolbarWindow32", NativeWindowHandle=0, GetParentControl=lambda: band
    )
    adapter = _bare_adapter()
    assert adapter._ancestor_classes(leaf, 100) == [
        "#32770",
        "Address Band Root",
        "ToolbarWindow32",
    ]
    assert adapter._ancestor_classes(top, 100) == ["#32770"]


def test_ancestor_classes_refuse_a_walk_that_does_not_reach_the_window():
    """A partial chain would be trusted by the policy, so it is an error (A15)."""
    from types import SimpleNamespace

    adapter = _bare_adapter()
    # the root of the UIA tree is reached before the expected window handle
    root = SimpleNamespace(ClassName="Pane", NativeWindowHandle=7, GetParentControl=lambda: None)
    leaf = SimpleNamespace(ClassName="Edit", NativeWindowHandle=0, GetParentControl=lambda: root)
    with pytest.raises(ToolError, match="could not trace"):
        adapter._ancestor_classes(leaf, 100)
    # a chain longer than the cap, which never reaches the window
    loop = SimpleNamespace(ClassName="Loop", NativeWindowHandle=0)
    loop.GetParentControl = lambda: loop
    with pytest.raises(ToolError, match="could not trace"):
        adapter._ancestor_classes(loop, 100)


def _win32_with_children(classes: list[str], alive: bool = True, broken_at: int | None = None):
    """A `_Win32` whose EnumChildWindows walks fake children (handle = index) of the given
    window classes, calling the callback until it says stop. Like ctypes, it swallows an
    exception raised by the callback and simply stops. `broken_at`: the child whose class
    lookup raises. `alive`: what IsWindow says about the window afterwards."""
    from types import SimpleNamespace

    from ghost.tools.desktop.windows import _Win32

    w = object.__new__(_Win32)
    w._enum_proc = lambda fn: fn

    def enum_children(_hwnd, callback, _lparam):
        for handle in range(len(classes)):
            try:
                if not callback(handle, 0):
                    break
            except Exception:
                break  # what ctypes does with an exception in a callback

    def class_name(handle):
        if handle == broken_at:
            raise OSError("GetClassNameW failed")
        return classes[handle]

    w.user32 = SimpleNamespace(EnumChildWindows=enum_children)
    w.exists = lambda hwnd: alive
    w.class_name = class_name
    return w


@pytest.mark.parametrize(
    "classes",
    [
        ["Static", "SHELLDLL_DefView"],
        ["Static", "shelldll_defview"],  # case does not matter
        ["WorkerW", "ReBarWindow32", "Address Band Root"],
    ],
)
def test_a_window_with_a_shell_browser_descendant_is_reported(classes):
    assert _win32_with_children(classes).hosts_shell_browser(100) is True


def test_a_window_without_one_is_not_reported():
    assert _win32_with_children(["Static", "Button", "Edit"]).hosts_shell_browser(100) is False
    assert _win32_with_children([]).hosts_shell_browser(100) is False


def test_a_window_too_big_to_scan_counts_as_a_browser_fail_closed():
    from ghost.tools.desktop.windows import _BROWSER_SCAN_CAP

    assert _win32_with_children(["Edit"] * (_BROWSER_SCAN_CAP + 1)).hosts_shell_browser(1) is True
    assert _win32_with_children(["Edit"] * _BROWSER_SCAN_CAP).hosts_shell_browser(1) is False


def test_a_window_that_is_gone_counts_as_a_browser_fail_closed():
    """EnumChildWindows on a dead handle visits nothing, which must not read as "no browser"."""
    assert _win32_with_children([], alive=False).hosts_shell_browser(100) is True
    assert _win32_with_children(["Edit"], alive=False).hosts_shell_browser(100) is True


@pytest.mark.parametrize("broken_at", [0, 1, 2])
def test_an_error_inside_the_scan_counts_as_a_browser_fail_closed(broken_at):
    """ctypes swallows an exception in the callback and stops the scan early: a browser that
    comes after the failure would be missed, so the failure itself is the answer."""
    w = _win32_with_children(["Edit", "Static", "Button", "SHELLDLL_DefView"], broken_at=broken_at)
    assert w.hosts_shell_browser(100) is True


def test_window_info_must_say_whether_it_hosts_a_browser():
    """No default: an adapter that forgets to look cannot silently report "no browser"."""
    from pydantic import ValidationError

    from ghost.tools.desktop import Rect, WindowInfo

    fields = dict(
        ref="w:1",
        title="t",
        class_name="c",
        pid=1,
        process_name="p",
        rect=Rect(left=0, top=0, right=1, bottom=1),
        monitor=0,
        is_foreground=False,
    )
    with pytest.raises(ValidationError, match="hosts_shell_browser"):
        WindowInfo(**fields)
    assert WindowInfo(**fields, hosts_shell_browser=True).hosts_shell_browser is True


# --- Phase 5: the stacking order that pictures are masked against --------------------------


class _FakeUser32:
    def __init__(self, windows):
        self._w = windows

    def IsWindowVisible(self, h):  # noqa: N802
        return self._w[h]["visible"]

    def IsIconic(self, h):  # noqa: N802
        return self._w[h].get("iconic", False)


class _FakeWin32:
    def __init__(self, windows):
        self.windows = windows
        self.user32 = _FakeUser32(windows)

    def top_level_windows(self):
        return list(self.windows)  # topmost first, as EnumWindows gives them

    def cloaked(self, h):
        return self.windows[h].get("cloaked", False)

    def rect(self, h):
        return self.windows[h]["rect"]

    def pid(self, h):
        return self.windows[h]["pid"]

    def class_name(self, h):
        return self.windows[h]["cls"]

    def owner_of(self, h):
        return self.windows[h].get("owner", 0)

    def process_name(self, pid):
        return {5: "notepad", 6: "chat"}.get(pid, "")


def _adapter_with(windows):
    from ghost.tools.desktop.windows import WindowsAdapter

    adapter = WindowsAdapter.__new__(WindowsAdapter)  # no Windows needed: the Win32 layer is fake
    adapter._w = _FakeWin32(windows)
    return adapter


def test_stacking_keeps_the_order_and_untitled_windows_and_drops_what_is_not_drawn():
    box = Rect(left=0, top=0, right=100, bottom=50)
    empty = Rect(left=5, top=5, right=5, bottom=50)
    windows = {
        10: {"visible": True, "rect": box, "pid": 5, "cls": "#32768"},  # a menu: untitled, kept
        11: {"visible": True, "rect": box, "pid": 6, "cls": "Chat"},
        12: {"visible": False, "rect": box, "pid": 6, "cls": "Hidden"},
        13: {"visible": True, "cloaked": True, "rect": box, "pid": 6, "cls": "Cloaked"},
        14: {"visible": True, "iconic": True, "rect": box, "pid": 6, "cls": "Minimised"},
        15: {"visible": True, "rect": empty, "pid": 6, "cls": "NoArea"},
        16: {"visible": True, "rect": box, "pid": 0, "cls": "Unknown"},  # owner unknown
        17: {"visible": True, "rect": box, "pid": 5, "cls": "Notepad", "owner": 18},
    }
    stack = _adapter_with(windows).stacking()
    assert [(e.ref, e.pid, e.process_name, e.class_name) for e in stack] == [
        ("w:10", 5, "notepad", "#32768"),
        ("w:11", 6, "chat", "Chat"),
        ("w:16", 0, "", "Unknown"),  # kept, and its pid 0 makes it foreign for every target
        ("w:17", 5, "notepad", "Notepad"),
    ]
    assert all(e.rect == box for e in stack)
    assert [e.owner for e in stack] == [None, None, None, "w:18"]  # A113: who owns whom
