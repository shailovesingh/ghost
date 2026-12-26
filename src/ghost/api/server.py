"""The local web server of `ghost ui` (decisions D46, D47).

What it promises: it listens on 127.0.0.1 only (fixed here, not a setting); every API call and the
WebSocket need the launch token; the Host header must be exactly `127.0.0.1:<port>` and the
WebSocket's Origin the page's own; there are no CORS headers; the page cannot be framed and may run
only its own script. Nothing here decides what Ghost may do: that stays in the executor.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import socket
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import FastAPI, Header, HTTPException, WebSocket
from pydantic import ValidationError
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ghost.api.messages import MAX_FRAME_CHARS, Hello, StatusMsg, parse_from_page, summarize
from ghost.api.session import Launch, Page, UiSession
from ghost.config import Settings
from ghost.log import add_secret
from ghost.services.store import Services

log = logging.getLogger("ghost.ui")

LOCAL_HOST = "127.0.0.1"  # fixed in code: a setting is one edit from 0.0.0.0 (D46)
HELLO_SECONDS = 5.0  # a WebSocket that has not said hello by then is closed
STATIC_DIR = Path(__file__).parent / "static"
_VIOLATION = 1008  # WebSocket close code: policy violation
TICK_SECONDS = 15.0  # how often the schedules are looked at
TELEMETRY_OFF = {
    "tracing": False,
    "metrics": False,
    "logs": False,
    "operation_spans": False,
    "auto_configure": False,
}


def content_security_policy(port: int) -> str:
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self'",  # no inline script, no eval
            "style-src 'self'",
            "img-src 'self'",
            f"connect-src 'self' ws://{LOCAL_HOST}:{port}",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


class _Guard:
    """Answers 421 unless the Host header is exactly ours, and adds the security headers to every
    answer. Pure ASGI, so it covers the WebSocket handshake and the static files too."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        self.app = app
        self.host = f"{LOCAL_HOST}:{port}".encode()
        self.headers = [
            (b"content-security-policy", content_security_policy(port).encode()),
            (b"x-frame-options", b"DENY"),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"cache-control", b"no-store"),
            (b"cross-origin-resource-policy", b"same-origin"),
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)  # lifespan
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *self.headers]}
            await send(message)

        # Exactly one Host header, exactly ours (a rebinding page arrives under its own name).
        if [v for k, v in scope["headers"] if k == b"host"] != [self.host]:
            if scope["type"] == "websocket":
                await receive()  # the connect event, then refuse the handshake
                await send({"type": "websocket.close", "code": _VIOLATION})
            else:
                response = PlainTextResponse("Misdirected request", status_code=421)
                await response(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)


class _Violation(Exception):
    """The page broke the protocol: close the connection."""


def _same(given: str | None, expected: str) -> bool:
    return given is not None and hmac.compare_digest(given.encode(), expected.encode())


def _parse(raw: str):  # -> messages.Message
    if len(raw) > MAX_FRAME_CHARS:
        raise _Violation
    try:
        return parse_from_page(raw)
    except ValidationError:
        raise _Violation from None


async def _text(websocket: WebSocket) -> str | None:
    """The next text frame; None when the page has gone. A binary frame is a violation."""
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        return None
    text = message.get("text")
    if text is None:
        raise _Violation
    return text


def create_app(session: UiSession, token: str, port: int, static_dir: Path = STATIC_DIR) -> ASGIApp:
    # FastAPI 0.168 brings `opentelemetry-api` and has telemetry on by default (its auto-configure
    # follows an environment variable). Ghost sends nothing out on its own account (like D32 for
    # LangGraph tracing): everything is off in code, whatever the environment says (A125).
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, telemetry=TELEMETRY_OFF)
    origin = f"http://{LOCAL_HOST}:{port}"

    @app.get("/api/status", response_model=StatusMsg)
    def status(x_ghost_token: Annotated[str | None, Header()] = None) -> StatusMsg:
        if not _same(x_ghost_token, token):
            raise HTTPException(status_code=401, detail="token required")
        return session.status()

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        # Browsers apply no same-origin rule to WebSockets: refuse any page but our own, before
        # the handshake completes.
        if websocket.headers.get("origin") != origin:
            await websocket.close(code=_VIOLATION)
            return
        await websocket.accept()
        # Nothing is sent until the page has shown the token.
        try:
            first = await asyncio.wait_for(_text(websocket), HELLO_SECONDS)
            if first is None:
                return
            hello = _parse(first)
            if not isinstance(hello, Hello) or not _same(hello.token, token):
                raise _Violation
        except (TimeoutError, _Violation):
            await websocket.close(code=_VIOLATION)
            return

        page = Page(asyncio.get_running_loop())
        session.attach(page)
        pump = asyncio.create_task(page.pump(websocket))
        try:
            while (raw := await _text(websocket)) is not None:
                msg = _parse(raw)
                if isinstance(msg, Hello):  # one hello per connection
                    raise _Violation
                session.handle(page, msg)
        except _Violation:
            page.close(_VIOLATION)  # queued behind what is already waiting to be sent
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(pump), 2)
        finally:
            session.detach(page)
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump

    if static_dir.is_dir():  # the files hold no data, so they need no token
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
    return _Guard(app, port)


# --- running it ----------------------------------------------------------------------------


class _Server(uvicorn.Server):
    """uvicorn, with Ctrl+C also stopping the running task before the server shuts down."""

    def __init__(self, config: uvicorn.Config, on_exit) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig: int, frame) -> None:
        self._on_exit()
        super().handle_exit(sig, frame)

    @contextlib.contextmanager
    def capture_signals(self):
        """uvicorn 0.58 re-raises every signal it captured once it has shut down, so that the
        program dies "as usual": Ctrl+C then ends with a KeyboardInterrupt traceback and Ctrl+Break
        with the default handler, before `serve()` can clean up (A122). Ghost has handled the
        signal itself (the task is cancelled, the server stopped), so the list is emptied and
        `serve()` ends normally. Only the signals this server captured are dropped."""
        with super().capture_signals():
            try:
                yield
            finally:
                self._captured_signals.clear()


def bind(port: int) -> socket.socket:
    """A listening socket on 127.0.0.1 (port 0: any free one)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no other program may share the port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((LOCAL_HOST, port))
        sock.listen(100)
    except OSError:
        sock.close()
        raise
    return sock


def make_server(
    settings: Settings, launch: Launch, token: str, services: Services | None = None
) -> tuple[uvicorn.Server, socket.socket, UiSession]:
    """Everything but running it: the bound socket (its port is known), the app and the server."""
    sock = bind(settings.ui_port)
    port = sock.getsockname()[1]
    session = UiSession(summarize(settings), launch, settings=settings, services=services)
    config = uvicorn.Config(
        create_app(session, token, port),
        host=LOCAL_HOST,
        port=port,
        log_config=None,  # uvicorn's loggers go through Ghost's own (redacting) handler
        log_level="warning",
        access_log=False,
        server_header=False,
        ws_max_size=4 * MAX_FRAME_CHARS,
        timeout_graceful_shutdown=3,
    )
    return _Server(config, session.close), sock, session


def _timer(session: UiSession, stop: threading.Event) -> None:
    """The schedules' clock (D85): it exists only while `ghost ui` runs."""
    while True:
        try:
            session.tick()
        except Exception:  # one bad tick must not end the schedules
            log.exception("the schedules could not be checked")
        if stop.wait(TICK_SECONDS):
            return


def serve(settings: Settings, launch: Launch, *, open_browser: bool = True) -> int:
    token = secrets.token_urlsafe(32)  # 256 bits, new at every launch
    add_secret(token)  # never in a log line
    try:
        server, sock, session = make_server(settings, launch, token)
    except OSError as e:
        print(f"Cannot listen on {LOCAL_HOST}:{settings.ui_port}: {e}", file=sys.stderr)
        return 2
    url = f"http://{LOCAL_HOST}:{sock.getsockname()[1]}/#t={token}"
    print(
        f"Ghost UI is running. Open this address (the part after # is the key for this run, "
        f"do not share it):\n  {url}\nCtrl+C stops the task and the server.",
        file=sys.stderr,
    )
    if open_browser and not webbrowser.open(url):
        print("No browser could be opened: open the address above yourself.", file=sys.stderr)
    stop = threading.Event()
    threading.Thread(
        target=_timer, args=(session, stop), name="ghost-ui-schedules", daemon=True
    ).start()
    try:
        server.run(sockets=[sock])
    finally:
        stop.set()
        session.shutdown()
        sock.close()
    return 0  # also after Ctrl+C or Ctrl+Break: stopping is what the owner asked for
