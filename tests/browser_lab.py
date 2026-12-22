"""A small made-up internet for the guard tests (`pytest -m browser`), all on 127.0.0.1.

`Lab` is a local HTTPS server with a throw-away certificate (made by the `openssl` program when the
tests start, never stored). Chromium reaches it the way it reaches the real web in Ghost: through
Ghost's own filter proxy, whose resolver says every name is a public address and whose connector
connects to the lab instead. Chromium is started with `--ignore-certificate-errors` for this alone.
Every request the server gets is written down, so a test asks the *server* whether a request
arrived, not the page. Names like `shop.test` and `evil.test` all lead to the one server; the
`Host` header tells them apart.
"""

from __future__ import annotations

import http.server
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ghost.tools.browser.proxy import FilterProxy

_CONF = """[req]
distinguished_name = dn
prompt = no
x509_extensions = v3
[dn]
CN = lab.test
[v3]
basicConstraints = CA:FALSE
"""


def make_certificate(folder: Path) -> tuple[Path, Path]:
    """A self-signed certificate and key for the lab; the test is skipped without `openssl`."""
    exe = shutil.which("openssl")
    if exe is None:
        pytest.skip("the guard tests need the `openssl` program to make a throw-away certificate")
    conf = folder / "openssl.cnf"
    conf.write_text(_CONF)
    cert, key = folder / "lab.pem", folder / "lab.key"
    env = {**os.environ, "OPENSSL_CONF": str(conf)}
    subprocess.run(
        [exe, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(key), "-out", str(cert), "-config", str(conf)],
        check=True, capture_output=True, env=env, timeout=60,
    )  # fmt: skip
    return cert, key


class Lab:
    """The server. `pages[(host, path)]` is an HTML body, `redirects[(host, path)]` is
    `(status, location)`. `hits` is every request, in order, as `(method, host, path_and_query)`."""

    def __init__(self, cert: Path, key: Path) -> None:
        self.pages: dict[tuple[str, str], str] = {}
        self.redirects: dict[tuple[str, str], tuple[int, str]] = {}
        self.hits: list[tuple[str, str, str]] = []
        self._changed = threading.Condition()
        lab = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a) -> None:  # noqa: ANN002
                pass

            def handle_any(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                host = (self.headers.get("host") or "").split(":")[0]
                if self.path != "/favicon.ico":
                    with lab._changed:
                        lab.hits.append((self.command, host, self.path))
                        lab._changed.notify_all()
                key = (host, self.path.split("?")[0])
                if key in lab.redirects:
                    status, where = lab.redirects[key]
                    self.send_response(status)
                    self.send_header("location", where)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                body = lab.pages.get(key, "<title>other</title>other").encode()
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_any

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def proxy(self) -> FilterProxy:
        """Ghost's own filter proxy, with a resolver that calls every name public and a connector
        that connects to this server."""
        return FilterProxy(
            resolver=lambda host: ["93.184.216.34"],
            connector=lambda address, port, timeout: socket.create_connection(
                ("127.0.0.1", self.port), timeout
            ),
        )

    # -- what the server saw -----------------------------------------------------------

    def reached(self, host: str) -> list[tuple[str, str]]:
        with self._changed:
            return [(m, p) for m, h, p in self.hits if h == host]

    def wait_until(self, check: Callable[[], bool], timeout: float = 10.0) -> bool:
        """Wait (on the server's own signal, no polling) until `check()` holds."""
        end = time.monotonic() + timeout
        with self._changed:
            while not check():
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._changed.wait(left)
        return True
