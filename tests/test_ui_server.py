"""The UI server's walls (decision D46): the token, Host, Origin, headers, the address and the
checks on every message. Each attack in the plan's section 3 has a test here."""

import json
import logging
import socket
import threading

import pytest
from starlette.websockets import WebSocketDisconnect
from ui_support import HOST, PORT, TOKEN, make_ui

from ghost.api import server as server_module
from ghost.api.messages import MAX_TASK_CHARS, Start
from ghost.api.server import LOCAL_HOST, bind, content_security_policy, make_server
from ghost.config import Settings
from ghost.log import add_secret, redact, setup_logging

# The test client's event loop opens a loopback socket pair (Windows): loopback only, never more.
pytestmark = pytest.mark.usefixtures("loopback")


@pytest.fixture
def ui(tmp_path):
    return make_ui(tmp_path, launch=lambda *a: None)


# --- the token ------------------------------------------------------------------------------


def test_the_status_call_needs_the_token(ui):
    assert ui.client.get("/api/status").status_code == 401
    assert ui.client.get("/api/status", headers={"x-ghost-token": "wrong"}).status_code == 401
    assert ui.client.get("/api/status", headers={"x-ghost-token": ""}).status_code == 401
    assert ui.client.get("/api/status", headers={"x-ghost-token": TOKEN[:-1]}).status_code == 401
    assert ui.client.get("/api/status", headers={"x-ghost-token": TOKEN + "x"}).status_code == 401


def test_a_token_with_odd_characters_is_refused_not_a_crash(ui):
    r = ui.client.get("/api/status", headers={"x-ghost-token": "caf\u00e9".encode("latin-1")})
    assert r.status_code == 401


def test_the_token_is_not_accepted_in_the_address_or_a_cookie(ui):
    assert ui.client.get(f"/api/status?token={TOKEN}").status_code == 401
    assert ui.client.get("/api/status", headers={"cookie": f"token={TOKEN}"}).status_code == 401
    assert (
        ui.client.get("/api/status", headers={"authorization": f"Bearer {TOKEN}"}).status_code
        == 401
    )


def test_the_status_with_the_token_is_a_summary_without_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_this_is_the_secret_key_value_1234567890")
    ui = make_ui(tmp_path, launch=lambda *a: None)
    r = ui.client.get("/api/status", headers={"x-ghost-token": TOKEN})
    assert r.status_code == 200
    body = r.json()
    assert body["running"] is False and body["settings"]["agent_model"] == "openai/gpt-oss-120b"
    assert body["settings"]["llm_host"] == "api.groq.com"
    assert "gsk_" not in r.text and "secret" not in r.text.lower()


def test_the_static_files_need_no_token_and_the_api_docs_do_not_exist(ui):
    page = ui.client.get("/")
    assert page.status_code == 200 and '<div id="root">' in page.text
    asset = page.text.split('src="')[1].split('"')[0]
    assert ui.client.get(asset).status_code == 200
    for path in ("/docs", "/redoc", "/openapi.json", "/api/nothing", "/../../pyproject.toml"):
        assert ui.client.get(path).status_code in (404, 401), path


def test_the_page_cannot_walk_out_of_the_static_folder(ui):
    for path in (
        "/..%2f..%2fpyproject.toml",
        "/%2e%2e/%2e%2e/pyproject.toml",
        "/assets/..%5c..%5c",
    ):
        r = ui.client.get(path)
        assert r.status_code == 404 and "[project]" not in r.text, path


def test_a_websocket_without_the_token_gets_nothing_and_is_closed(ui):
    with ui.connect(hello=False) as sock:
        sock.send({"type": "hello", "token": "wrong"})
        with pytest.raises(WebSocketDisconnect) as e:
            sock.next()
        assert e.value.code == 1008


def test_a_websocket_that_says_nothing_is_closed_after_the_wait_and_gets_nothing(ui, monkeypatch):
    monkeypatch.setattr(server_module, "HELLO_SECONDS", 0.3)
    with ui.connect(hello=False) as sock, pytest.raises(WebSocketDisconnect) as e:
        sock.next()  # the first thing that arrives is the close: nothing was sent before it
    assert e.value.code == 1008


def test_the_right_token_gets_the_status_first(ui):
    with ui.connect() as sock:
        first = sock.next()
    assert first["type"] == "status" and first["running"] is False
    assert first["settings"]["browser"] is False


@pytest.mark.parametrize(
    "first",
    [
        {"type": "start", "task": "hi"},  # anything but hello first
        {"type": "stop"},
        {"type": "hello"},
        {"type": "hello", "token": 5},
        {"type": "hello", "token": TOKEN, "extra": 1},
        {"type": "hello", "token": "x" * 300},
        "not json",
        "[]",
        "null",
    ],
)
def test_a_first_message_that_is_not_a_valid_hello_closes_the_connection(ui, first):
    with ui.connect(hello=False) as sock:
        sock.send(first)
        with pytest.raises(WebSocketDisconnect):
            sock.next()


# --- Host and Origin -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        f"localhost:{PORT}",
        f"127.0.0.1:{PORT + 1}",
        "127.0.0.1",
        f"evil.test:{PORT}",
        f"127.0.0.1:{PORT}.evil.test",
        f"[::1]:{PORT}",
        f"127.0.0.2:{PORT}",
        f"127.0.0.1:{PORT} ",
    ],
)
def test_another_host_header_is_refused_with_421_even_with_the_token(ui, host):
    for path in ("/", "/api/status", "/assets/x.js"):
        r = ui.client.get(path, headers={"host": host, "x-ghost-token": TOKEN})
        assert r.status_code == 421, (path, host)
        assert "Misdirected" in r.text


def test_a_websocket_under_another_host_is_refused_before_anything_is_sent(ui):
    for host in (
        f"localhost:{PORT}",
        "evil.test",
        "127.0.0.1",
        f"127.0.0.1:{PORT + 1}",
        "testserver",
    ):
        with pytest.raises(WebSocketDisconnect), ui.connect(host=host):
            pass


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.test",
        f"http://evil.test:{PORT}",
        f"http://localhost:{PORT}",
        f"http://127.0.0.1:{PORT + 1}",
        f"https://127.0.0.1:{PORT}",
        f"http://127.0.0.1:{PORT}/",
        "null",
        "",
    ],
)
def test_a_websocket_from_another_origin_is_refused_before_hello(ui, origin):
    with (
        pytest.raises(WebSocketDisconnect),
        ui.client.websocket_connect("/ws", headers={"origin": origin}),
    ):
        pass


def test_a_websocket_without_an_origin_is_refused(ui):
    with (
        pytest.raises(WebSocketDisconnect),
        ui.client.websocket_connect("/ws", headers={"host": HOST}),
    ):
        pass


# --- headers ---------------------------------------------------------------------------------


def all_answers(ui):
    return [
        ui.client.get("/"),
        ui.client.get("/api/status"),
        ui.client.get("/api/status", headers={"x-ghost-token": TOKEN}),
        ui.client.get("/", headers={"host": "evil.test"}),
        ui.client.get("/missing"),
        ui.client.options("/api/status", headers={"origin": "http://evil.test"}),
        ui.client.get("/api/status", headers={"origin": "http://evil.test"}),
    ]


def test_every_answer_forbids_framing_and_inline_script(ui):
    for r in all_answers(ui):
        csp = r.headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert "script-src 'self'" in csp and "object-src 'none'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "*" not in csp
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["cache-control"] == "no-store"


def test_there_are_no_cors_headers_on_any_answer(ui):
    for r in all_answers(ui):
        assert not [h for h in r.headers if h.lower().startswith("access-control-")], r.url
    preflight = ui.client.options(
        "/api/status",
        headers={
            "origin": "http://evil.test",
            "access-control-request-method": "GET",
            "access-control-request-headers": "x-ghost-token",
        },
    )
    assert preflight.status_code in (400, 401, 404, 405) and "access-control-allow-origin" not in (
        preflight.headers
    )


def test_the_policy_allows_the_websocket_to_this_server_only():
    csp = content_security_policy(PORT)
    assert f"connect-src 'self' ws://127.0.0.1:{PORT}" in csp
    assert "http:" not in csp and "https:" not in csp and "data:" not in csp


# --- the address ------------------------------------------------------------------------------


def test_the_socket_is_bound_to_127_0_0_1_only():
    sock = bind(0)
    try:
        host, port = sock.getsockname()
        assert host == "127.0.0.1" == LOCAL_HOST and port > 0
        assert sock.family == socket.AF_INET
    finally:
        sock.close()


def test_no_setting_changes_the_address(tmp_path, monkeypatch):
    assert "ui_port" in Settings.model_fields
    assert not [f for f in Settings.model_fields if "host" in f and "ui" in f or f == "ui_host"]
    monkeypatch.setenv("GHOST_UI_HOST", "0.0.0.0")
    monkeypatch.setenv("GHOST_UI_PORT", "0")
    server, sock, _ = make_server(Settings(), lambda *a: None, TOKEN)
    try:
        assert sock.getsockname()[0] == "127.0.0.1"
        assert server.config.host == "127.0.0.1"
        assert server.config.access_log is False
        assert server.config.server_header is False
    finally:
        sock.close()


@pytest.mark.parametrize("bad", ["-1", "65536", "abc"])
def test_the_port_setting_is_checked(monkeypatch, bad):
    monkeypatch.setenv("GHOST_UI_PORT", bad)
    with pytest.raises(ValueError):
        Settings()


def test_a_real_server_answers_on_loopback_and_refuses_the_wrong_host(loopback):
    """The real uvicorn: a socket on 127.0.0.1, the page, and a WebSocket with the right and the
    wrong Origin."""
    from websockets.sync.client import connect

    server, sock, session = make_server(Settings(), lambda *a: None, TOKEN)
    port = sock.getsockname()[1]
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            threading.Event().wait(0.05)
        assert server.started
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        r = conn.getresponse()
        assert r.status == 200 and "frame-ancestors 'none'" in r.getheader(
            "content-security-policy"
        )
        assert r.getheader("server") is None
        r.read()
        conn.request("GET", "/", headers={"Host": f"localhost:{port}"})
        r = conn.getresponse()
        assert r.status == 421
        r.read()
        conn.close()

        with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOKEN}))
            assert json.loads(ws.recv(5))["type"] == "status"
        with (
            pytest.raises(Exception),  # noqa: B017
            connect(f"ws://127.0.0.1:{port}/ws", origin="http://evil.test") as ws,
        ):
            ws.recv(5)
    finally:
        session.stop()
        server.should_exit = True
        thread.join(10)
        sock.close()


# --- every message is checked ---------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "nope"},
        {"type": "start"},
        {"type": "start", "task": ""},
        {"type": "start", "task": "   "},
        {"type": "start", "task": "x" * (MAX_TASK_CHARS + 1)},
        {"type": "start", "task": 5},
        {"type": "start", "task": "ok", "extra": True},
        {"type": "answer", "id": "a", "ops_hash": "b"},
        {"type": "answer", "id": "a", "ops_hash": "b", "approve": "yes"},
        {"type": "answer", "id": "a", "ops_hash": "b", "approve": 1},
        {"type": "answer", "id": 1, "ops_hash": "b", "approve": True},
        {"type": "stop", "now": True},
        {"type": "hello", "token": TOKEN},  # a second hello
        {},
        "not json",
        "[1]",
        '{"type": "stop"} trailing',
        "x" * 20_000,
    ],
)
def test_an_invalid_message_closes_the_connection(ui, bad):
    with ui.connect() as sock:
        sock.until("status")
        sock.send(bad)
        with pytest.raises(WebSocketDisconnect) as e:
            sock.next()
        assert e.value.code == 1008
    assert ui.launched == [] and not ui.session.running


def test_a_binary_frame_closes_the_connection(ui):
    with ui.connect() as sock:
        sock.until("status")
        sock.ws.send_bytes(b'{"type":"stop"}')
        with pytest.raises(WebSocketDisconnect):
            sock.next()


def test_a_task_of_exactly_the_limit_is_accepted(tmp_path):
    seen = []
    ui = make_ui(tmp_path, launch=lambda task, *a: seen.append(task))
    with ui.connect() as sock:
        sock.until("status")
        sock.send({"type": "start", "task": "x" * MAX_TASK_CHARS})
        sock.until("notice")  # launch returned None
    assert seen == ["x" * MAX_TASK_CHARS]


# --- one page at a time ---------------------------------------------------------------------


def test_a_second_page_replaces_the_first_which_is_told_and_closed(ui):
    with ui.connect() as first:
        assert first.next()["type"] == "status"
        with ui.connect() as second:
            assert second.next()["type"] == "status"
            assert first.next() == {
                "type": "notice",
                "text": "Another page took over this Ghost session.",
            }
            with pytest.raises(WebSocketDisconnect) as e:
                first.next()
            assert e.value.code == 4001
            assert ui.session.page is not None  # the second page is the current one
            second.send({"type": "stop"})
            second.send({"type": "start", "task": "again"})
            assert second.until("notice")  # still served


def test_the_replaced_page_cannot_start_a_task(tmp_path):
    seen = []
    ui = make_ui(tmp_path, launch=lambda task, *a: seen.append(task))
    with ui.connect() as first:
        first.until("status")
        old_page = ui.session.page
        with ui.connect() as second:
            second.until("status")
            ui.session.handle(old_page, Start(type="start", task="sneaky"))
    assert seen == []


# --- the token is never logged ----------------------------------------------------------------


def test_the_token_is_redacted_from_every_log_line(capsys):
    root = logging.getLogger()
    before = root.handlers[:]
    try:
        setup_logging("INFO", secrets=["the-api-key-value"])
        add_secret(TOKEN)
        logging.getLogger("ghost.ui").warning("the page said %s and %s", TOKEN, "the-api-key-value")
        try:
            raise RuntimeError(f"failed with {TOKEN}")
        except RuntimeError:
            logging.getLogger("ghost.ui").exception("oops")
    finally:
        root.handlers[:] = before
    err = capsys.readouterr().err
    assert err.count("***") >= 3 and TOKEN not in err and "the-api-key-value" not in err


def test_add_secret_does_nothing_for_an_empty_value():
    add_secret("")  # an empty value would otherwise replace between every two characters
    assert redact("abc") == "abc"


def test_the_first_ctrl_c_also_stops_the_running_task_before_the_server_shuts_down():
    import signal

    stopped = []
    config = server_module.uvicorn.Config(lambda *a: None, host=LOCAL_HOST, port=0)
    server = server_module._Server(config, lambda: stopped.append(True))
    server.handle_exit(signal.SIGINT, None)
    assert stopped == [True] and server.should_exit  # the task is told, and uvicorn still stops


def test_a_captured_ctrl_c_is_not_raised_again_after_the_server_stopped(monkeypatch):
    """A128: uvicorn re-raises every signal it captured once it has shut down (Ctrl+C would end
    `ghost ui` with a traceback, Ctrl+Break before the clean-up). Ghost empties uvicorn's private
    list first; if a uvicorn upgrade renames it, this default-suite test fails, not only the
    opt-in real-console test."""
    import signal

    raised = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    config = server_module.uvicorn.Config(lambda *a: None, host=LOCAL_HOST, port=0)
    server = server_module._Server(config, lambda: None)
    assert isinstance(server._captured_signals, list)  # the private name Ghost relies on
    with server.capture_signals():  # (the main thread: uvicorn installs its handlers here)
        server.handle_exit(signal.SIGINT, None)
        assert server._captured_signals == [signal.SIGINT]  # uvicorn did capture it
    assert raised == []  # ... and nothing was raised again on the way out


def test_ctrl_c_with_a_page_open_and_a_question_waiting_ends_the_server_and_cancels_the_task(
    loopback, tmp_path
):
    """The real server in a thread; what a Ctrl+C does is its signal handler, called by hand (a
    real console Ctrl+C cannot be sent from a test)."""
    import signal
    import time

    from conftest import make_env
    from fake_llm import FakeLLM, call, reply
    from ui_support import make_launch
    from websockets.sync.client import connect

    env = make_env(tmp_path, desktop_apps=())
    (env.root / "a.txt").write_text("x")
    llm = FakeLLM(
        reply(call("fs__move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")}))
    )
    results: list = []
    server, sock, session = make_server(env.settings, make_launch(env, llm, [], results), TOKEN)
    port = sock.getsockname()[1]
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            threading.Event().wait(0.05)
        with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}") as ws:
            ws.send(json.dumps({"type": "hello", "token": TOKEN}))
            ws.send(json.dumps({"type": "start", "task": "move it"}))
            kinds = []
            while "approval" not in kinds:
                kinds.append(json.loads(ws.recv(10))["type"])
            began = time.monotonic()
            server.handle_exit(signal.SIGINT, None)  # what Ctrl+C in the console does
            thread.join(15)
            assert not thread.is_alive(), "the server did not stop with a page still connected"
        session.shutdown(10)
        assert time.monotonic() - began < 15
        assert [r.status for r in results] == ["cancelled"]
        assert (env.root / "a.txt").exists() and not (env.root / "b.txt").exists()
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def test_fastapis_own_telemetry_is_off_whatever_the_environment_says(tmp_path, monkeypatch):
    # FastAPI 0.168 brings opentelemetry-api and would auto-configure from this variable (A125)
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    ui = make_ui(tmp_path, launch=lambda *a: None)
    config = ui.client.app.app._telemetry
    for part in ("tracing", "metrics", "logs", "operation_spans", "auto_configure"):
        assert config[part] is False, part
    assert not ui.client.app.app._native_telemetry.enabled()
