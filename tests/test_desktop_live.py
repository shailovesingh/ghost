"""Opt-in desktop tests: `uv run pytest -m desktop` (Windows only).

They drive ONLY `tests/helpers/target_window.py`, a window Ghost starts itself with a unique
title and kills by pid afterwards. They never focus, type into, click or close any other window.
`type_text`, `focus_window` and `click` briefly take focus or move the pointer on the live
desktop (decision D19). Screenshots are written under pytest's `tmp_path`, never into the repo.
"""

from __future__ import annotations

import contextlib
import os
import struct
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import make_env

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop only"),
]

HELPER = Path(__file__).parent / "helpers" / "target_window.py"
DIALOG_HELPER = Path(__file__).parent / "helpers" / "open_dialog.py"


@dataclass
class Target:
    proc: subprocess.Popen
    pid: int
    hwnd: int
    title: str

    @property
    def ref(self) -> str:
        return f"w:{self.hwnd}"


@pytest.fixture
def start_target():
    started: list[tuple[subprocess.Popen, int]] = []

    def start(label: str = "main", x: int = 300, y: int = 200, owner: int | None = None) -> Target:
        title = f"GhostTarget {label} {uuid.uuid4().hex[:8]}"
        extra = [] if owner is None else [str(owner)]
        proc = subprocess.Popen(
            [sys.executable, str(HELPER), title, str(x), str(y), *extra],
            stdout=subprocess.PIPE,
            text=True,
        )
        line = proc.stdout.readline().split()  # "READY <pid> <hwnd>"
        assert line[:1] == ["READY"], f"target window did not start: {line}"
        pid, hwnd = int(line[1]), int(line[2])
        started.append((proc, pid))
        return Target(proc, pid, hwnd, title)

    yield start
    for proc, pid in started:  # kill exactly the processes we started, by pid
        for victim in {proc.pid, pid}:
            with contextlib.suppress(OSError):  # already gone
                os.kill(victim, 9)
        proc.wait(timeout=10)
        proc.stdout.close()


@pytest.fixture
def env(tmp_path):
    return make_env(
        tmp_path
    )  # the real WindowsAdapter, a fake approver that says yes (tests that expect a denial
    # set `env.approver.approve = False`, so a regression fails without acting)


def tree(env, target):
    obs = env.run("desktop.ui_tree", {"window": target.ref, "max_depth": 3})
    assert obs.ok, obs.error
    return obs.data["nodes"]


def find(nodes, **want):
    (node,) = [n for n in nodes if all(n[k] == v for k, v in want.items())]
    return node


def wait_for(predicate, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def window_titles(env) -> list[str]:
    obs = env.run("desktop.list_windows", {"limit": 200})
    assert obs.ok, obs.error
    return [w.get("title", "") for w in obs.data["windows"]]


def test_screen_info_reports_per_monitor_physical_pixels(env):
    obs = env.run("desktop.screen_info", {})
    assert obs.ok and obs.data["dpi_awareness"] == "per-monitor"
    assert obs.data["monitors"] and obs.data["monitors"][0]["width"] >= 800


def test_list_windows_finds_the_target(env, start_target):
    target = start_target()
    obs = env.run("desktop.list_windows", {"limit": 200})
    (mine,) = [w for w in obs.data["windows"] if w.get("title") == target.title]
    assert mine["ref"] == target.ref and mine["pid"] == target.pid
    assert mine["process_name"].lower().startswith("python") and mine["monitor"] == 0


def test_ui_tree_finds_the_edit_box_and_the_button(env, start_target):
    target = start_target()
    nodes = tree(env, target)
    edit = find(nodes, control_type="Edit", automation_id="100")
    button = find(nodes, control_type="Button", name="Press me")
    assert "value" in edit["patterns"] and "invoke" in button["patterns"]
    assert edit["rect"]["right"] > edit["rect"]["left"] and button["enabled"]
    assert edit["window_ref"] == target.ref


def test_set_value_then_read_back(env, start_target):
    target = start_target()
    edit = find(tree(env, target), automation_id="100")
    obs = env.run("desktop.set_value", {"element": edit["ref"], "text": "hello from ghost"})
    assert obs.ok and obs.verified is True, obs.error
    assert find(tree(env, target), automation_id="100")["value"] == "hello from ghost"
    (request,) = env.approver.requests
    assert "hello from ghost" in request.ops[0] and "python" in request.ops[0]


def test_the_allow_list_is_enforced_on_a_real_window(tmp_path, start_target):
    """With nothing listed, input is refused for everyone and the agent sees nothing; listing
    the helper's process (python) allows exactly that. Nothing is ever typed here."""
    target = start_target()
    (tmp_path / "closed").mkdir()
    (tmp_path / "opened").mkdir()
    closed = make_env(tmp_path / "closed", desktop_apps=())
    closed.approver.approve = False  # a regression would be refused here, not typed
    closed.executor.agent_tools = frozenset({"desktop.list_windows", "desktop.ui_tree"})
    edit = find(tree(closed, target), automation_id="100")  # a person may still read it
    for caller in ("cli", "agent"):
        obs = closed.executor.execute(
            "desktop.set_value", {"element": edit["ref"], "text": "x"}, caller=caller
        )
        assert obs.status == "denied" and not closed.approver.requests
    listing = closed.executor.execute("desktop.list_windows", {"limit": 200}, caller="agent")
    assert listing.status == "denied" or target.title not in str(listing.data)
    if listing.ok:
        assert listing.data["hidden_windows"] >= 1
    assert closed.executor.execute(
        "desktop.ui_tree", {"window": target.ref}, caller="agent"
    ).denied_by
    assert find(tree(closed, target), automation_id="100")["value"] in ("", None)

    opened = make_env(tmp_path / "opened", desktop_apps=("python",))
    opened.executor.agent_tools = frozenset({"desktop.list_windows"})
    obs = opened.executor.execute("desktop.list_windows", {"limit": 200}, caller="agent")
    assert obs.ok, obs.error
    assert target.title in [w.get("title") for w in obs.data["windows"]]
    assert opened.approver.requests[0].source == "the AI agent"  # a window listing is asked


def test_type_text_then_read_back_including_syntax_characters(env, start_target):
    target = start_target()
    edit = find(tree(env, target), automation_id="100")
    text = "{Win}r +^%~ (x) {Ctrl}a line two\nend"  # must arrive literally, not as keys
    obs = env.run("desktop.type_text", {"element": edit["ref"], "text": text})
    assert obs.ok and obs.verified is True, (obs.error, obs.data)
    assert obs.data["typed"] == len(text)
    value = find(tree(env, target), automation_id="100")["value"]
    assert value == text


def test_type_text_longer_than_one_chunk(env, start_target):
    target = start_target()
    edit = find(tree(env, target), automation_id="100")
    text = "".join(chr(ord("a") + i % 26) for i in range(100))
    obs = env.run("desktop.type_text", {"element": edit["ref"], "text": text})
    assert obs.ok and obs.verified is True, (obs.error, obs.data)


def test_invoke_presses_the_button(env, start_target):
    target = start_target()
    button = find(tree(env, target), name="Press me")
    obs = env.run("desktop.invoke", {"element": button["ref"]})
    assert obs.ok and obs.verified is None
    assert wait_for(lambda: target.title + " [pressed]" in window_titles(env))


def test_click_presses_the_button_after_the_occlusion_check(env, start_target):
    target = start_target()
    button = find(tree(env, target), name="Press me")
    obs = env.run("desktop.click", {"element": button["ref"]})
    assert obs.ok and obs.verified is None, obs.error
    assert wait_for(lambda: target.title + " [pressed]" in window_titles(env))


def test_click_is_refused_when_another_window_covers_the_button(env, start_target):
    below = start_target("below", x=300, y=200)
    start_target("above", x=300, y=200)  # created last, topmost, same place: covers `below`
    button = find(tree(env, below), name="Press me")
    obs = env.run("desktop.click", {"element": button["ref"]})
    assert obs.status == "error" and "covered by" in obs.error
    assert below.title + " [pressed]" not in window_titles(env)


def test_focus_window_on_the_window_that_was_just_started(env, start_target):
    target = start_target()  # a new window starts in front, so Windows allows this
    obs = env.run("desktop.focus_window", {"window": target.ref})
    if obs.verified is False:
        pytest.skip("Windows' foreground rules refused the focus change here")
    assert obs.ok and obs.verified is True
    assert env.run("desktop.screen_info", {}).data["foreground"]["ref"] == target.ref


def test_focus_window_moves_the_foreground_between_two_windows(env, start_target):
    first = start_target("first", x=100, y=100)
    second = start_target("second", x=600, y=300)  # created last: probably in front
    obs = env.run("desktop.focus_window", {"window": first.ref})
    if obs.verified is False:
        pytest.skip("Windows' foreground rules refused the focus change here")
    assert obs.ok and obs.verified is True
    fg = env.run("desktop.screen_info", {}).data["foreground"]
    assert fg["ref"] == first.ref
    assert second.ref != fg["ref"]


def test_password_fields_are_redacted_and_refuse_text(env, start_target):
    env.approver.approve = False  # a regression of the denial must not act
    target = start_target()
    nodes = tree(env, target)
    box = find(nodes, automation_id="102")
    assert box["is_password"] is True and box["value"] is None
    for tool in ("desktop.set_value", "desktop.type_text"):
        obs = env.run(tool, {"element": box["ref"], "text": "hunter2"})
        assert obs.status == "denied" and "password" in obs.error


def test_monitor_screenshot_has_the_physical_resolution(env):
    monitor = env.run("desktop.screen_info", {}).data["monitors"][0]
    obs = env.run("desktop.screenshot", {"monitor": monitor["index"]})
    assert obs.ok, obs.error
    path = Path(obs.data["path"])
    assert path.is_relative_to(env.data) and path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", path.read_bytes()[16:24])  # PNG IHDR
    assert (width, height) == (monitor["width"], monitor["height"])
    assert (obs.data["width"], obs.data["height"]) == (monitor["width"], monitor["height"])


def test_window_screenshot_matches_the_window_rect(env, start_target):
    target = start_target()
    obs = env.run("desktop.screenshot", {"window": target.ref})
    assert obs.ok, obs.error
    rect = obs.data["rect"]
    assert obs.data["width"] == rect["right"] - rect["left"] > 100


def test_input_to_a_vanished_window_is_denied(env, start_target):
    env.approver.approve = False  # a regression of the denial must not act
    target = start_target()
    ref = target.ref
    os.kill(target.pid, 9)
    target.proc.wait(timeout=10)
    assert wait_for(lambda: target.title not in window_titles(env))
    obs = env.run("desktop.focus_window", {"window": ref})
    assert obs.status == "denied" and "window not found" in obs.error


def test_an_owned_window_of_another_process_is_not_inside_its_owners_tree(env, start_target):
    """UI Automation lists owned popups (dialogs) in their owner's subtree even when another
    process owns them. They must only be reachable through their own window reference, where the
    per-window deny rules apply."""
    env.approver.approve = False  # the one input call below must be denied, not approved
    owner = start_target("owner", x=100, y=100)
    popup = start_target("popup", x=500, y=300, owner=owner.hwnd)
    assert owner.pid != popup.pid
    own_nodes = tree(env, owner)
    assert own_nodes
    assert not [n for n in own_nodes if n["pid"] == popup.pid]  # nothing of it is walked into
    # ... but a stub, with no name or content, says it exists and where to look
    (stub,) = [n for n in own_nodes if n["owned_window"]]
    assert stub["owned_window"] == popup.ref and stub["control_type"] == "Window"
    assert stub["ref"] == "" and stub["name"] == "" and stub["value"] is None
    # The popup is fully readable through its own reference ...
    popup_edit = find(tree(env, popup), automation_id="100")
    assert popup_edit["window_ref"] == popup.ref
    # ... and its element is not found when addressed through the owner's window.
    via_owner = popup_edit["ref"].replace(f"e:{popup.hwnd}:", f"e:{owner.hwnd}:")
    obs = env.run("desktop.set_value", {"element": via_owner, "text": "x"})
    assert obs.status == "denied" and "not found" in obs.error
    assert not env.approver.requests


@pytest.fixture
def start_open_dialog(tmp_path):
    """A Ghost-owned process showing a common file dialog on an empty folder."""
    started: list[tuple[subprocess.Popen, int]] = []

    def start(mode: str = "open") -> Target:
        folder = tmp_path / "empty"
        folder.mkdir(exist_ok=True)
        proc = subprocess.Popen(
            [sys.executable, str(DIALOG_HELPER), str(folder), mode],
            stdout=subprocess.PIPE,
            text=True,
        )
        line = proc.stdout.readline().split()  # "READY <pid>"
        assert line[:1] == ["READY"], f"dialog helper did not start: {line}"
        pid = int(line[1])
        started.append((proc, pid))
        return Target(proc, pid, 0, "")

    yield start
    for proc, pid in started:
        for victim in {proc.pid, pid}:
            with contextlib.suppress(OSError):
                os.kill(victim, 9)
        proc.wait(timeout=10)
        proc.stdout.close()


def read_dialog(env, dialog):
    """`(window, nodes)` of a started file dialog, read through `ui_tree` (reading is allowed)."""

    def find_dialog():
        obs = env.run("desktop.list_windows", {"limit": 200})
        return [w for w in obs.data["windows"] if w.get("pid") == dialog.pid]

    assert wait_for(lambda: bool(find_dialog()), seconds=10)
    window = find_dialog()[0]
    assert window["class_name"] == "#32770" and window["process_name"].lower().startswith("python")
    obs = env.run("desktop.ui_tree", {"window": window["ref"], "max_depth": 8, "max_nodes": 500})
    assert obs.ok, obs.error
    return window, obs.data["nodes"]


def test_the_address_bar_in_an_open_dialog_is_denied(env, start_open_dialog):
    """The dialog hosts the shell's address bar (it runs what is typed) in an ordinary program's
    process. The approver says no, so a regression of the denial fails instead of typing."""
    env.approver.approve = False
    _, nodes = read_dialog(env, start_open_dialog())
    bar = [n for n in nodes if "Address Band Root" in n["host_classes"]]
    assert {"Address Band Root", "Breadcrumb Parent"} <= {n["class_name"] for n in nodes}
    assert len(bar) >= 3

    for node in bar:
        for tool, args in [
            ("desktop.click", {"element": node["ref"]}),
            ("desktop.set_value", {"element": node["ref"], "text": "calc"}),
            ("desktop.type_text", {"element": node["ref"], "text": "calc\n"}),
        ]:
            result = env.run(tool, args)
            assert result.status == "denied", (node, tool, result.error)
            assert "file dialog" in result.error or "address bar" in result.error, (node, tool)
    assert not env.approver.requests  # denied before any prompt


@pytest.mark.parametrize("mode", ["open", "save"])
def test_every_part_of_a_file_dialog_is_denied_for_input_but_can_be_read(
    env, start_open_dialog, mode
):
    """A13: a file dialog is the shell's file browser inside an ordinary app, so its File name
    box, folder tree and file list reach every path, around GHOST_ALLOWED_ROOTS. All input to
    the window is denied before any prompt (and the approver says no, so a regression cannot
    type); reading it stays allowed."""
    env.approver.approve = False
    window, nodes = read_dialog(env, start_open_dialog(mode))
    by_type: dict[str, dict] = {}
    for n in nodes:
        if n["ref"]:
            by_type.setdefault(n["control_type"], n)
    (box,) = [n for n in nodes if n["control_type"] == "Edit" and n["name"] == "File name:"]
    folder_tree = [n for n in nodes if n["control_type"] == "TreeItem"]
    assert folder_tree, "the folder tree should be readable"
    file_list = [n for n in nodes if n["control_type"] in {"List", "ListItem", "DataItem"}]
    # the File name edit is a sibling of the browser view: only the window gives it away
    assert not {"Address Band Root", "Breadcrumb Parent"} & set(box["host_classes"])
    targets = [box, folder_tree[0], *file_list[:2], by_type["Button"]]
    for node in targets:
        for tool, args in [
            ("desktop.click", {"element": node["ref"]}),
            ("desktop.invoke", {"element": node["ref"]}),
            ("desktop.set_value", {"element": node["ref"], "text": "C:\\x\\a.bat"}),
            ("desktop.type_text", {"element": node["ref"], "text": "C:\\x\\a.bat\n"}),
        ]:
            result = env.run(tool, args)
            assert result.status == "denied", (node["control_type"], tool, result.error)
            assert "file dialog browses the whole disk" in result.error, (node, tool)
    focus = env.run("desktop.focus_window", {"window": window["ref"]})
    assert focus.status == "denied" and "file dialog" in focus.error
    assert not env.approver.requests  # every one of them denied before any prompt
    # reading is still fine: the tree above came through ui_tree, and a screenshot of the window
    shot = env.run("desktop.screenshot", {"window": window["ref"]})
    assert shot.ok, shot.error
