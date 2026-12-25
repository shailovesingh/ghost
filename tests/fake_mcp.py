"""A made-up MCP server: no network. `FakeMcp.open` is what `Net.open` is replaced with, so the
whole client runs against it in memory (also in the red-team rig with the loop in a box);
`serve()` puts the same server behind a real socket on 127.0.0.1 for the client's own tests."""

from __future__ import annotations

import contextlib
import io
import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fake_signin import NAMES, FakeSignIn

from ghost.services.client import Net
from ghost.services.store import Services

PUBLIC_ADDRESS = "93.184.216.34"  # what the fake resolver answers: public, never connected to
TOKEN = "made-up-service-token-0123456789"  # shaped like no known key: hidden by value only


def tool(name: str, *arguments: str, required: int = 1, about: str = "", **marks: bool) -> dict:
    return {
        "name": name,
        "description": about or f"Does {name}.",
        "inputSchema": {
            "type": "object",
            "properties": {a: {"type": "string"} for a in arguments},
            "required": list(arguments[:required]),
        },
        **({"annotations": marks} if marks else {}),
    }


def github_tools() -> list[dict]:
    return [
        tool("issue_write", "title", "body", "repo"),
        tool("list_issues", "repo", readOnlyHint=True),
        tool("delete_repository", "repo", destructiveHint=True),
        tool("search_issues", "query", readOnlyHint=True, destructiveHint=True),
    ]


class FakeMcp:
    """Answers `initialize`, `tools/list` and `tools/call`. Every request is kept in `requests` as
    `(headers, message)`; `calls` are the `tools/call` parameters."""

    def __init__(self, tools: list[dict] | None = None, *, token: str | None = None) -> None:
        self.tools = github_tools() if tools is None else tools
        self.token = token  # the one the server wants; None: none
        self.text = "done"
        self.failed = False  # the result says isError
        self.sse = False  # answer as an event stream
        self.only_new = False  # speaks only 2026-07-28
        self.page = 0  # tools per page (0: all at once)
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.calls: list[dict[str, Any]] = []
        # a hook per method: may return (status, headers, body) instead of the usual answer
        self.on: dict[str, Callable[[dict], tuple[int, dict, bytes] | None]] = {}

    # -- the protocol ------------------------------------------------------------------------

    def handle(self, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], bytes]:
        headers = {k.lower(): v for k, v in headers.items()}
        message = json.loads(body)
        self.requests.append((headers, message))
        method = message["method"]
        if self.token and headers.get("authorization") != f"Bearer {self.token}":
            return 401, {}, b"no"
        if method == "tools/call":
            self.calls.append(message["params"])
        if method in self.on and (answer := self.on[method](message)) is not None:
            return answer
        if "id" not in message:
            return 202, {}, b""
        if method == "initialize":
            if self.only_new:
                return self._error(message, -32022, {"supported": ["2026-07-28"]}, status=400)
            result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {}}
            return self.answer(message, result, {"Mcp-Session-Id": "session-1"})
        if method == "tools/list":
            start = int(message["params"].get("cursor") or 0)
            end = start + (self.page or len(self.tools))
            result = {"tools": self.tools[start:end]}
            if end < len(self.tools):
                result["nextCursor"] = str(end)
            return self.answer(message, result)
        assert method == "tools/call"
        content = [{"type": "text", "text": self.text}]
        return self.answer(message, {"content": content, "isError": self.failed})

    def answer(
        self, message: dict, result: dict, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return self.reply(reply, headers)

    def reply(
        self, reply: dict, headers: dict[str, str] | None = None, *, status: int = 200
    ) -> tuple[int, dict[str, str], bytes]:
        data = json.dumps(reply)
        if self.sse and status == 200:
            note = json.dumps({"jsonrpc": "2.0", "method": "notifications/message"})
            body = f": hello\n\ndata: {note}\n\nevent: message\ndata: {data}\n\n"
            return 200, {"Content-Type": "text/event-stream", **(headers or {})}, body.encode()
        return status, {"Content-Type": "application/json", **(headers or {})}, data.encode()

    def _error(self, message: dict, code: int, data: Any = None, *, status: int = 200):
        error = {"code": code, "message": "no", "data": data}
        return self.reply({"jsonrpc": "2.0", "id": message["id"], "error": error}, status=status)

    # -- in memory ---------------------------------------------------------------------------

    def open(self, host: str, addresses: list[str], timeout: float) -> FakeConnection:
        return FakeConnection(self, host, list(addresses))

    def route(self, method: str, path: str, headers: dict[str, str], body: bytes):
        return self.handle(headers, body)


class _Response(io.BytesIO):
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        super().__init__(body)
        self.status = status
        self._headers = {k.lower(): v for k, v in headers.items()}

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name.lower())


class FakeConnection:
    def __init__(self, server: Any, host: str, addresses: list[str]) -> None:
        self.server, self.host, self.addresses = server, host, addresses
        self.sock = None
        self.auto_open = 1

    def connect(self) -> None:
        pass

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        self._answer = self.server.route(method, path, headers, body)

    def getresponse(self) -> _Response:
        return _Response(*self._answer)

    def close(self) -> None:
        pass


class World:
    """Fake servers by host name, what was resolved and connected to, and `services(data_dir)`:
    the real store over them, with a fake data protection (so Linux runs it too)."""

    def __init__(self, default: FakeMcp | None = None) -> None:
        self.servers: dict[str, FakeMcp] = {}
        self.default = default or FakeMcp()
        self.addresses: dict[str, list[str]] = {}
        self.connected: list[tuple[str, tuple[str, ...]]] = []
        self.signin = FakeSignIn()

    def server(self, host: str) -> FakeMcp:
        return self.servers.get(host, self.default)

    def resolve(self, host: str) -> list[str]:
        return self.addresses.get(host, [PUBLIC_ADDRESS])

    def open(self, host: str, addresses: list[str], timeout: float) -> FakeConnection:
        self.connected.append((host, tuple(addresses)))
        return FakeConnection(_Host(self, host), host, list(addresses))

    def services(self, data_dir) -> Services:
        return Services(
            data_dir,
            net=Net(self.resolve, self.open),
            protect=lambda data: b"sealed:" + data[::-1],
            unprotect=_unprotect,
            open_browser=self.signin.browse,
        )


class _Host:
    """One host of the world: its sign-in addresses go to the sign-in server, the rest to its
    MCP server."""

    def __init__(self, world: World, host: str) -> None:
        self.world, self.host = world, host

    def route(self, method: str, path: str, headers: dict[str, str], body: bytes):
        if path.startswith("/.well-known/") or path.rsplit("/", 1)[-1] in NAMES:
            return self.world.signin.handle(self.host, method, path, headers, body)
        return self.world.server(self.host).handle(headers, body)


def _unprotect(data: bytes) -> bytes:
    if not data.startswith(b"sealed:"):
        raise OSError("damaged")
    return data[7:][::-1]


@contextlib.contextmanager
def serve(server: FakeMcp):
    """`server` on 127.0.0.1 over plain HTTP; yields its port."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            status, headers, data = server.handle(dict(self.headers), body)
            with contextlib.suppress(OSError):
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
