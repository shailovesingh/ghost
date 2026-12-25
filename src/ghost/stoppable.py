"""One HTTPS request that Stop and a time limit can cut at any moment (A188, A191, A196).

Shared by web search and the connected services. The rules are subtle, so they live once:
nothing is sent after an abort, a closed connection is never reopened to send, and an abort shuts
down the plain socket only, so nothing can ever go out unencrypted.
"""

from __future__ import annotations

import contextlib
import http.client
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from ghost.tools.base import ToolError

_SLICE = 0.1

# Raises when the task is stopped or out of time; called while waiting.
Check = Callable[[], None]


def wait(
    work: Callable[[], Any],
    check: Check,
    timeout: float,
    late: str,
    abort: Callable[[], None] = lambda: None,
) -> Any:
    """Run `work` on a thread; stop waiting on Stop, the deadline or after `timeout` (then
    `ToolError(late)`), calling `abort` to cut its connection."""
    box: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            box.append((True, work()))
        except BaseException as e:  # handed to the waiting thread
            box.append((False, e))

    thread = threading.Thread(target=run, daemon=True, name="ghost-request")
    thread.start()
    end = time.monotonic() + timeout
    try:
        while thread.is_alive():
            check()
            if time.monotonic() > end:
                raise ToolError(late)
            thread.join(_SLICE)
    except BaseException:
        abort()
        raise
    ok, value = box[0]
    if not ok:
        raise value
    return value


def exchange(
    conn: http.client.HTTPConnection,
    path: str,
    body: str | bytes,
    headers: dict[str, str],
    read: Callable[[http.client.HTTPResponse], Any],
    check: Check,
    timeout: float,
    *,
    late: str,
    stopped: str,
    on_send: Callable[[], None] = lambda: None,
    method: str = "POST",
) -> Any:
    """One request on `conn`, then `read(response)`. `on_send` is called just before the request is
    written: from then on it may have reached the server. The connection is closed afterwards."""
    conn.auto_open = 0  # a closed connection is never reopened to send (A188)
    sock: list[socket.socket] = []
    lock = threading.Lock()  # so an abort either sees the socket or stops the send
    aborted = False

    def work() -> Any:
        conn.connect()
        with lock:
            if aborted:  # Stop or the time limit came while connecting: nothing is sent
                conn.close()  # opened after `abort` closed, so closed here (A196)
                raise ToolError(stopped)
            sock.append(conn.sock)
            on_send()
        conn.request(method, path, body, headers)
        return read(conn.getresponse())

    def abort() -> None:
        nonlocal aborted
        with lock:
            aborted = True
            for s in sock:
                # the plain socket's shutdown: `SSLSocket.shutdown` drops the TLS state first,
                # and a send in that moment would go out unencrypted, key and all (A191)
                with contextlib.suppress(OSError, TypeError):
                    socket.socket.shutdown(s, socket.SHUT_RDWR)
        conn.close()

    try:
        return wait(work, check, timeout, late, abort)
    finally:
        conn.close()
