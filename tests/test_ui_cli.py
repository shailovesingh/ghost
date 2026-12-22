"""`ghost ui` as the command line sees it: the address it prints, the browser, the key, the port,
and that the console prompt is not what answers while the page runs a task (D46, D47)."""

import io
import os
import re
import socket
import subprocess
import sys

import pytest
from fake_llm import FakeLLM, call, finish, reply

from ghost.__main__ import main
from ghost.agent.record import TaskResult
from ghost.security.approval import ApprovalResult
from ghost.tools.base import CancelToken

pytestmark = pytest.mark.usefixtures("loopback")


class Model(FakeLLM):
    model = "fake/model"


@pytest.fixture
def ui_env(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", f'["{root.as_posix()}"]')
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: Model())
    return root


def address(err: str) -> tuple[str, int, str]:
    m = re.search(r"http://(127\.0\.0\.1):(\d+)/#t=([A-Za-z0-9_-]+)", err)
    assert m, err
    return m.group(1), int(m.group(2)), m.group(3)


@pytest.fixture
def no_server(monkeypatch):
    """Stop `serve` at the point where uvicorn would run, and keep what it was given."""
    ran = []
    monkeypatch.setattr("ghost.api.server._Server.run", lambda self, sockets=None: ran.append(self))
    return ran


def test_ui_prints_a_loopback_address_with_a_fresh_256_bit_key(
    ui_env, no_server, capsys, monkeypatch
):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    assert main(["ui"]) == 0
    first = address(capsys.readouterr().err)
    assert main(["ui"]) == 0
    second = address(capsys.readouterr().err)
    for host, port, token in (first, second):
        assert host == "127.0.0.1" and port > 0
        assert len(token) == 43  # token_urlsafe(32): 256 bits
    assert first[2] != second[2]  # new at each launch
    assert opened == [f"http://127.0.0.1:{p}/#t={t}" for _, p, t in (first, second)]


def test_no_browser_only_prints_the_address(ui_env, no_server, capsys, monkeypatch):
    monkeypatch.setattr("webbrowser.open", lambda url: pytest.fail("a browser was opened"))
    assert main(["ui", "--no-browser"]) == 0
    assert "Ghost UI is running" in capsys.readouterr().err


def test_when_no_browser_can_be_opened_the_address_is_still_printed(
    ui_env, no_server, capsys, monkeypatch
):
    monkeypatch.setattr("webbrowser.open", lambda url: False)
    assert main(["ui"]) == 0
    err = capsys.readouterr().err
    assert "No browser could be opened" in err and address(err)


def test_the_key_is_printed_for_the_owner_but_never_logged(ui_env, no_server, capsys, monkeypatch):
    import logging

    root = logging.getLogger()
    before = root.handlers[:]
    try:
        assert main(["ui", "--no-browser"]) == 0
        token = address(capsys.readouterr().err)[2]
        logging.getLogger("ghost.ui").error("something with %s in it", token)
    finally:
        root.handlers[:] = before
    assert token not in capsys.readouterr().err


def test_ui_needs_the_same_things_as_do(monkeypatch, tmp_path, capsys, no_server):
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    assert main(["ui", "--no-browser"]) == 2  # no folders: the agent could touch nothing
    assert "GHOST_ALLOWED_ROOTS is empty" in capsys.readouterr().err
    assert no_server == []


def test_ui_without_a_key_stops_before_serving(monkeypatch, tmp_path, capsys, no_server):
    root = tmp_path / "r"
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", f'["{root.as_posix()}"]')
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    assert main(["ui", "--no-browser"]) == 2
    assert "Cannot use the model" in capsys.readouterr().err and no_server == []


def test_a_port_that_is_taken_is_reported_not_taken_over(ui_env, capsys, monkeypatch):
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        monkeypatch.setenv("GHOST_UI_PORT", str(held.getsockname()[1]))
        assert main(["ui", "--no-browser"]) == 2
        assert "Cannot listen on 127.0.0.1" in capsys.readouterr().err
    finally:
        held.close()


def test_a_chosen_port_is_used(ui_env, no_server, capsys, monkeypatch):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv("GHOST_UI_PORT", str(port))
    assert main(["ui", "--no-browser"]) == 0
    assert address(capsys.readouterr().err)[1] == port


def test_the_task_runs_on_the_pages_approver_not_the_console(ui_env, monkeypatch):
    """What `ghost ui` hands to the session: it builds the executor around the approver and cancel
    token it is given, and runs the same `run_task`."""
    launches = []
    monkeypatch.setattr(
        "ghost.api.server.serve",
        lambda settings, launch, open_browser=True: launches.append(launch) or 0,
    )
    (ui_env / "a.txt").write_text("x")
    llm = Model(
        reply(call("fs__move", {"src": str(ui_env / "a.txt"), "dst": str(ui_env / "b.txt")})),
        reply(finish("done", "moved", [1])),
    )
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    assert main(["ui", "--no-browser"]) == 0
    (launch,) = launches

    asked = []

    class PageApprover:
        def ask(self, request):
            asked.append(request)
            return ApprovalResult(True, request.ops_hash)

    # a console prompt would be refused here (stdin is not a console): only the page's approver
    # can have approved this
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    out = io.StringIO()
    result = launch("move it", CancelToken(), PageApprover(), out)
    assert isinstance(result, TaskResult) and result.status == "done"
    assert len(asked) == 1 and asked[0].tool == "fs.move" and asked[0].source == "the AI agent"
    assert (ui_env / "b.txt").exists() and "[1] fs.move" in out.getvalue()


def test_the_launch_uses_the_given_cancel_token(ui_env, monkeypatch):
    launches = []
    monkeypatch.setattr(
        "ghost.api.server.serve",
        lambda settings, launch, open_browser=True: launches.append(launch) or 0,
    )
    llm = Model(reply(call("sys__info", {})))
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    main(["ui", "--no-browser"])
    cancel = CancelToken()
    cancel.cancel()  # Stop was pressed: the task ends cancelled before its first model request
    result = launches[0]("anything", cancel, object(), io.StringIO())
    assert result.status == "cancelled" and llm.seen == []


def test_a_launch_that_cannot_build_the_agent_returns_none(ui_env, monkeypatch, capsys):
    launches = []
    monkeypatch.setattr(
        "ghost.api.server.serve",
        lambda settings, launch, open_browser=True: launches.append(launch) or 0,
    )
    main(["ui", "--no-browser"])
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: None)
    assert launches[0]("x", CancelToken(), object(), io.StringIO()) is None


# --- fastapi and uvicorn are loaded only by `ghost ui` --------------------------------------------

_PROBE = """
import sys
import ghost.__main__ as m
from ghost.agent import graph, record, store  # what `ghost do` loads
import ghost.llm, ghost.executor, ghost.tools
assert m.main(["info", "--json"]) == 0
assert m.main(["tools"]) == 0
names = ("fastapi", "uvicorn", "starlette", "ghost.api")
bad = sorted(n for n in names if n in sys.modules)
print("LOADED", bad)
if len(sys.argv) > 1:
    import ghost.api.server
    print("AFTER", sorted(n for n in ("fastapi", "uvicorn", "starlette") if n in sys.modules))
"""


def test_do_and_info_never_load_fastapi_or_uvicorn(tmp_path):
    run = lambda *extra: subprocess.run(  # noqa: E731
        [sys.executable, "-I", "-c", _PROBE, *extra],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        env=dict(os.environ),
    )
    plain = run()
    assert plain.returncode == 0, plain.stderr
    assert "LOADED []" in plain.stdout
    both = run("also")  # and the probe really sees them when the server module is imported
    assert both.returncode == 0, both.stderr
    assert "AFTER ['fastapi', 'starlette', 'uvicorn']" in both.stdout
