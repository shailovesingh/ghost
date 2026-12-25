"""Signing in from the page and from `ghost connections` (9c Part B), against fakes."""

import json
import logging

import pytest
from fake_llm import FakeLLM, finish, reply
from fake_mcp import World, tool
from test_mcp_ui import service, status
from ui_support import make_ui, wait_until_idle

import ghost.__main__ as cli
from ghost.log import redact
from ghost.security.approval import ApprovalResult

pytestmark = pytest.mark.usefixtures("loopback")


def ask(ws, name="notion") -> dict:
    ws.send({"type": "connection_signin", "service": name})
    return ws.until("signin_pending")


def confirm(ws, pending) -> None:
    ws.send({"type": "connection_signin_confirm", "id": pending["id"]})
    assert status(ws)["signing_in"] == pending["name"]


def done(ws) -> dict:
    return status(ws, lambda m: not m["signing_in"])


@pytest.fixture
def page(tmp_path):
    world = World()
    ui = make_ui(tmp_path, FakeLLM(reply(finish())), world=world)
    with ui.connect() as ws:
        status(ws)
        yield ui, ws, world


def test_sign_in_from_the_page_shows_both_hosts_and_no_secret(page, caplog):
    ui, ws, world = page
    with caplog.at_level(logging.DEBUG):
        pending = ask(ws, "todoist")
        assert (pending["host"], pending["sign_in_host"]) == ("ai.todoist.net", "todoist.com")
        assert world.connected == [] and world.signin.opened == []  # nothing before the yes
        confirm(ws, pending)
        card = service(done(ws), "todoist")
    assert card["connected"] and card["signed_in"] and not card["has_token"]
    shown = json.dumps(ws.seen) + json.dumps(ui.env.all_rows())
    for secret in world.signin.issued:
        assert secret not in shown and secret not in redact(caplog.text, [])
    ws.send({"type": "connection_remove", "service": "todoist"})
    assert status(ws)["connecting"]
    assert not service(status(ws, lambda m: not m["connecting"]), "todoist")["connected"]
    assert len(world.signin.revoked) == 2 and ws.of("notice") == []


def test_the_page_says_when_the_service_did_not_cancel(page):
    ui, ws, world = page
    confirm(ws, ask(ws))
    done(ws)
    world.signin.on["revoke"] = lambda form: (500, {}, b"")
    ws.send({"type": "connection_remove", "service": "notion"})
    assert "did not confirm" in ws.until("notice")["text"]


def test_an_id_is_good_once_and_the_page_names_no_address(page):
    ui, ws, world = page
    for name in ("github", "https://evil.test/mcp", "nothing"):
        ws.send({"type": "connection_signin", "service": name})
        assert "no sign-in" in ws.until("notice")["text"]
    pending = ask(ws)
    ws.send({"type": "connection_signin_confirm", "id": "not-it"})
    assert "no such sign-in" in ws.until("notice")["text"]
    ws.send({"type": "connection_signin_confirm", "id": pending["id"]})  # spent
    assert "no such sign-in" in ws.until("notice")["text"]
    assert world.signin.opened == []


def test_cancel_closes_an_open_sign_in(page):
    ui, ws, world = page
    world.signin.visit = lambda port, path, query: None
    confirm(ws, ask(ws))
    ws.send({"type": "connection_add", "target": "learn", "token": ""})
    assert "Busy" in ws.until("notice")["text"]
    ws.send({"type": "connection_signin_cancel"})
    assert "cancelled" in ws.until("notice")["text"]
    assert not service(done(ws), "notion")["connected"]


def test_a_task_closes_an_open_sign_in(page):
    ui, ws, world = page
    world.signin.visit = lambda port, path, query: None
    confirm(ws, ask(ws))
    ws.send({"type": "start", "task": "do it"})
    assert "cancelled" in ws.until("notice")["text"]
    wait_until_idle(ui.session)
    assert ui.launched == ["do it"] and ui.env.data.joinpath("connections.json").exists() is False


def test_no_sign_in_while_a_task_runs(page):
    ui, ws, world = page
    ui.session._running = True
    ws.send({"type": "connection_signin", "service": "notion"})
    assert "Busy" in ws.until("notice")["text"]
    ui.session._running = False


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(root)]))
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    made_up = World()
    monkeypatch.setattr(cli, "Services", made_up.services)
    monkeypatch.setattr(cli, "stdin_is_console", lambda: True)
    return made_up


def yes(monkeypatch, approved=True):
    seen = []

    def answer(self, request):
        seen.append(request)
        return ApprovalResult(approved=approved, ops_hash=request.ops_hash)

    monkeypatch.setattr(cli.CliApprover, "ask", answer)
    return seen


def test_sign_in_on_the_command_line(world, monkeypatch, capsys):
    asked = yes(monkeypatch)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "")
    for name in ("notion", "linear"):  # Linear: an empty key means signing in
        assert cli.main(["connections", "add", name]) == 0
    assert "you sign in on mcp.linear.app" in asked[-1].ops
    assert cli.main(["connections"]) == 0
    assert cli.main(["connections", "remove", "notion"]) == 0
    shown = capsys.readouterr()
    assert "signed in" in shown.out and "told to cancel" in shown.out
    assert not [s for s in world.signin.issued if s in shown.out + shown.err]


def test_no_means_nothing_is_opened(world, monkeypatch):
    yes(monkeypatch, approved=False)
    assert cli.main(["connections", "add", "notion"]) == 3
    assert world.connected == [] and world.signin.opened == []


def test_ctrl_c_cancels_on_the_command_line(world, monkeypatch, capsys):
    yes(monkeypatch)

    def stop(url):
        raise KeyboardInterrupt

    monkeypatch.setattr(world.signin, "browse", stop)
    assert cli.main(["connections", "add", "notion"]) == 130
    assert "Cancelled" in capsys.readouterr().err


def test_the_page_says_what_is_off_that_was_on(page):  # A233
    ui, ws, world = page
    world.default.tools = [tool("notion-search", "q")]
    confirm(ws, ask(ws))
    done(ws)
    assert ws.of("notice") == []
    world.default.tools = [tool("notion-search", "q", "more")]
    confirm(ws, ask(ws))
    text = ws.until("notice")["text"]
    assert "ticks were kept" in text and "notion-search" in text
