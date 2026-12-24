"""Connecting from the page and from `ghost connections` (9c, Part A), against fakes."""

import json
import logging
from typing import Any

import pytest
from fake_mcp import TOKEN, FakeMcp, World, tool
from ui_support import Socket, make_ui

import ghost.__main__ as cli
from ghost.api import session as session_module
from ghost.log import redact
from ghost.storage import AuditLog

pytestmark = pytest.mark.usefixtures("loopback")  # the TestClient's own event loop


def status(ws: Socket, when=lambda m: True) -> dict[str, Any]:
    while True:
        msg = ws.until("status")
        if when(msg):
            return msg


def service(msg: dict[str, Any], name: str = "github") -> dict[str, Any]:
    (found,) = [s for s in msg["settings"]["services"] if s["id"] == name]
    return found


def add(ws: Socket, target: str = "github", token: str = TOKEN) -> dict[str, Any]:
    ws.send({"type": "connection_add", "target": target, "token": token})
    assert status(ws)["connecting"] is True
    return status(ws, lambda m: not m["connecting"])


@pytest.fixture
def page(tmp_path):
    ui = make_ui(tmp_path, world=World())
    with ui.connect() as ws:
        status(ws)
        yield ui, ws


def test_connect_tick_and_disconnect_from_the_page(page):
    ui, ws = page
    github = service(add(ws))
    assert github["connected"] and github["has_token"]
    tools = {t["name"]: t for t in github["tools"]}
    assert tools["issue_write"]["ticked"] and not tools["delete_repository"]["ticked"]

    version = tools["delete_repository"]["version"]
    tick = {"type": "connection_tick", "service": "github", "tool": "delete_repository"}
    ws.send({**tick, "version": "0" * len(version), "on": True})  # not the version they saw
    assert ws.until("notice")
    after = {t["name"]: t["ticked"] for t in service(status(ws))["tools"]}
    assert not after["delete_repository"]
    ws.send({**tick, "version": version, "on": True})
    after = {t["name"]: t["ticked"] for t in service(status(ws))["tools"]}
    assert after["delete_repository"]

    ws.send({"type": "connection_remove", "service": "github"})
    assert "Delete the token" in ws.until("notice")["text"]
    assert not service(status(ws))["connected"]
    rows = [r["tool"] for r in ui.env.all_rows()]
    assert rows == ["connections.add", "connections.tick", "connections.remove"]
    # the token went in and nowhere out
    assert TOKEN not in json.dumps(ws.seen) + json.dumps(ui.env.all_rows())
    assert TOKEN not in redact(f"token {TOKEN}", [])


def test_a_refused_token_is_told_in_fixed_words(tmp_path, caplog):
    ui = make_ui(tmp_path, world=World(FakeMcp(token="the-right-token-000000")))
    with caplog.at_level(logging.DEBUG), ui.connect() as ws:
        status(ws)
        assert not service(add(ws))["connected"]
        assert ws.of("notice")
        assert TOKEN not in json.dumps(ws.seen)
    assert TOKEN not in redact(caplog.text, [])
    assert not (ui.env.data / "connections.json").exists()


def test_their_own_server_is_shown_first_and_confirmed_once(page):
    ui, ws = page
    ws.send({"type": "connection_add", "target": "https://mcp.made-up.example/mcp", "token": ""})
    pending = ws.until("connection_pending")
    assert pending["host"] == "mcp.made-up.example"
    assert not (ui.env.data / "connections.json").exists()

    ws.send({"type": "connection_confirm", "id": "not-it", "token": ""})
    assert "no such server" in ws.until("notice")["text"]
    ws.send({"type": "connection_confirm", "id": pending["id"], "token": ""})  # spent
    assert "no such server" in ws.until("notice")["text"]

    ws.send({"type": "connection_add", "target": pending["url"], "token": ""})
    pending = ws.until("connection_pending")
    ws.send({"type": "connection_confirm", "id": pending["id"], "token": ""})
    own = service(
        status(
            ws,
            lambda m: (
                m["connecting"] is False
                and len(ws.of("status")) > 1
                and any(s["connected"] for s in m["settings"]["services"])
            ),
        ),
        "mcp.made-up.example",
    )
    assert own["connected"] and not any(t["ticked"] for t in own["tools"])


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "connection_add", "target": "github", "token": "x", "url": "https://evil.example"},
        {"type": "connection_tick", "service": "github", "tool": "a", "version": "b"},
        {"type": "connection_remove"},
    ],
)
def test_a_message_of_another_shape_is_refused(tmp_path, msg):
    world = World()
    ui = make_ui(tmp_path, world=world)
    with ui.connect() as ws:
        status(ws)
        ws.send(msg)
        with pytest.raises(Exception):  # noqa: B017, PT011 (the socket is closed)
            while True:
                ws.next(5)
    assert world.connected == []


def test_nothing_changes_while_a_task_runs(page):
    ui, ws = page
    ui.session._running = True
    ws.send({"type": "connection_add", "target": "github", "token": TOKEN})
    assert "Busy" in ws.until("notice")["text"]
    ui.session._running = False
    assert not (ui.env.data / "connections.json").exists()


# --- `ghost connections` --------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(root)]))
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    made_up = World()
    monkeypatch.setattr(cli, "Services", made_up.services)
    return made_up


def test_add_list_and_remove_on_the_command_line(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "stdin_is_console", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: TOKEN)
    assert cli.main(["connections", "add", "github"]) == 0
    assert cli.main(["connections"]) == 0
    shown = capsys.readouterr()
    assert "[x] issue_write" in shown.out and "[ ] delete_repository" in shown.out
    assert cli.main(["connections", "remove", "github"]) == 0
    assert "Delete it at the service too" in capsys.readouterr().out
    assert TOKEN not in shown.out + shown.err
    assert cli.main(["connections", "remove", "github"]) == 1


def test_a_token_is_never_read_from_a_pipe_or_an_argument(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "stdin_is_console", lambda: False)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: pytest.fail("read piped text"))
    assert cli.main(["connections", "add", "github"]) == 2
    with pytest.raises(SystemExit):
        cli.main(["connections", "add", "github", TOKEN])
    assert world.connected == []


def test_their_own_server_is_asked_first(world, monkeypatch):
    monkeypatch.setattr(cli, "stdin_is_console", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "")
    # no terminal to answer at: the console approver says no
    assert cli.main(["connections", "add", "https://mcp.made-up.example/mcp"]) == 3
    assert world.connected == []


def test_no_task_starts_while_a_service_is_being_connected(page):  # A215
    ui, ws = page
    ui.session._connecting = True
    ws.send({"type": "start", "task": "do it"})
    assert ws.until("notice") and ui.launched == []
    ui.session._connecting = False


def _null_tool() -> dict:
    odd = tool("odd", "a")
    odd["inputSchema"] = {"type": "object", "properties": None, "required": None}
    return odd


def test_a_tool_with_null_in_its_schema_does_not_break_the_page(tmp_path):  # A219
    ui = make_ui(tmp_path, world=World(FakeMcp([_null_tool()])))
    with ui.connect() as ws:
        status(ws)
        assert [t["name"] for t in service(add(ws))["tools"]] == ["odd"]


def test_the_page_starts_with_a_saved_file_that_holds_null(tmp_path):  # A219
    data = tmp_path / "data"
    audit = AuditLog(tmp_path / "setup.db")
    World(FakeMcp([tool("odd", "a")])).services(data).connect("github", TOKEN, audit, caller="cli")
    path = data / "connections.json"
    stored = json.loads(path.read_text())
    stored["connections"][0]["tools"][0]["input_schema"] = {"properties": None, "required": None}
    path.write_text(json.dumps(stored))
    ui = make_ui(tmp_path, world=World())  # builds the summary, as `make_server` does
    with ui.connect() as ws:
        assert service(status(ws))["tools"][0]["arguments"] == []


def test_connecting_ends_on_the_page_even_if_the_status_cannot_be_built(page, monkeypatch):
    ui, ws = page

    def broken(settings):
        raise TypeError("odd")

    monkeypatch.setattr(session_module, "summarize", broken)
    add(ws)  # waits for a status with `connecting` false
