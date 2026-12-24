"""The network filter: every request of Ghost's browser goes through this small proxy (D28).

It runs inside Ghost on `127.0.0.1` (random port), speaks only `CONNECT host:443` and:

- passes only encrypted connections to port 443 (a plain `http://` request is refused);
- looks the host up **once**, refuses the name if *any* answer is not a public address (this
  computer, the router, the local network, and the IPv6 forms that wrap an IPv4 address), and
  connects to exactly the address it checked, never to the name again (no DNS rebinding);
- bounds everything: header size and time, connections, idle time.

It never raises into the main thread (every connection is handled on its own daemon thread and
every error ends that one connection) and `stop()` closes every open connection, so shutting down
cannot hang. Only the standard library is used. The resolver and the connector are constructor
parameters so that tests need no network; nothing here reads a setting or an environment variable.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import re
import select
import socket
import socketserver
import threading
import time
from collections.abc import Callable

log = logging.getLogger("ghost.proxy")

MAX_HEAD = 8192  # bytes of request header we read
HEAD_SECONDS = 10.0  # for the whole header
CONNECT_SECONDS = 10.0
IDLE_SECONDS = 120.0
MAX_CONNECTIONS = 64
_MAX_ADDRESSES = 4  # how many of the checked addresses we try

Resolver = Callable[[str], list[str]]  # host name -> address strings
Connector = Callable[[str, int, float], socket.socket]  # checked address, port, timeout

_TARGET = re.compile(r"^(?:([A-Za-z0-9.-]{1,253})|\[([0-9A-Fa-f:.]{2,45})\]):(\d{1,5})$")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_TEREDO = ipaddress.ip_network("2001::/32")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")


def _public_v4(ip: ipaddress.IPv4Address) -> bool:
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for an address on the public internet. IPv6 forms that carry an IPv4 address
    (mapped, NAT64, 6to4) are judged by the IPv4 address inside; Teredo, IPv4-compatible and
    local-use NAT64 addresses are never public."""
    if isinstance(ip, ipaddress.IPv4Address):
        return _public_v4(ip)
    if ip.ipv4_mapped is not None:
        return _public_v4(ip.ipv4_mapped)
    if ip in _NAT64:
        return _public_v4(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip in _SIX_TO_FOUR:
        return _public_v4(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF))
    if ip in _NAT64_LOCAL or ip in _TEREDO or ip in _V4_COMPATIBLE:
        return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_site_local
    )


def system_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def tcp_connector(address: str, port: int, timeout: float) -> socket.socket:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((address, port))
    except BaseException:
        sock.close()
        raise
    return sock


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True  # a stuck connection never keeps Ghost from exiting
    allow_reuse_address = False
    request_queue_size = 32

    def __init__(self, proxy: FilterProxy) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.proxy = proxy

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        log.debug("proxy connection failed", exc_info=True)  # the default prints to stderr


class _Handler(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        self.server.proxy._serve(self.request)


class FilterProxy:
    def __init__(
        self,
        *,
        resolver: Resolver = system_resolver,
        connector: Connector = tcp_connector,
        max_connections: int = MAX_CONNECTIONS,
        allowed_hosts: frozenset[str] | None = None,  # None: any public host (the browser)
    ) -> None:
        self._allowed = allowed_hosts
        self._resolver = resolver
        self._connector = connector
        self._slots = threading.BoundedSemaphore(max_connections)
        self._lock = threading.Lock()
        self._open: set[socket.socket] = set()
        self._stopped = threading.Event()  # nothing is connected or relayed after stop() (A188)
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self.refusals: list[str] = []  # what was refused and why (for the log and the tests)

    @property
    def port(self) -> int:
        assert self._server is not None, "the proxy is not started"
        return int(self._server.server_address[1])

    def start(self) -> int:
        self._stopped.clear()
        server = self._server = _Server(self)
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},  # a stop() does not wait long
            name="ghost-proxy",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def stop(self) -> None:
        """Stop accepting, close every open connection. Never raises, never waits for a peer."""
        self._stopped.set()
        server, thread = self._server, self._thread
        self._server = self._thread = None
        try:
            if server is not None:
                if thread is not None and thread.is_alive():
                    server.shutdown()
                server.server_close()
        except Exception:
            log.debug("proxy shutdown failed", exc_info=True)
        with self._lock:
            sockets, self._open = list(self._open), set()
        for sock in sockets:
            _close(sock)
        if thread is not None:
            thread.join(2.0)

    # -- one connection ----------------------------------------------------------------

    def _track(self, sock: socket.socket) -> None:
        with self._lock:
            if not self._stopped.is_set():
                self._open.add(sock)
                return
        _close(sock)  # accepted or connected while stop() ran

    def _serve(self, conn: socket.socket) -> None:
        """Handle one client. Never raises."""
        if not self._slots.acquire(blocking=False):
            _reply(conn, "503 Service Unavailable")
            _close(conn)
            return
        made: list[socket.socket] = []  # the outgoing connection, once there is one
        self._track(conn)
        try:
            upstream = self._tunnel(conn, made)
            if upstream is not None:
                _relay(conn, upstream)
        except Exception:
            log.debug("proxy connection failed", exc_info=True)
        finally:
            for sock in (*made, conn):
                with self._lock:
                    self._open.discard(sock)
                _close(sock)
            self._slots.release()

    def _refuse(self, conn: socket.socket, status: str, why: str) -> None:
        self.refusals.append(why)
        log.info("proxy refused a request", extra={"why": why})
        _reply(conn, status)

    def _tunnel(self, conn: socket.socket, made: list[socket.socket]) -> socket.socket | None:
        """Read the request, check it and return the connected upstream socket, or None after
        answering with a refusal. The upstream socket is tracked (so `stop()` closes it) and put in
        `made` before anything else can fail, so the caller always closes it."""
        head, rest = _read_head(conn)
        if head is None:
            self._refuse(conn, "431 Request Header Fields Too Large", "no complete request header")
            return None
        first = head.split("\r\n", 1)[0].split(" ")
        if len(first) != 3 or not first[2].startswith("HTTP/1."):
            self._refuse(conn, "400 Bad Request", "malformed request line")
            return None
        method, target = first[0], first[1]
        if method != "CONNECT":
            self._refuse(conn, "405 Method Not Allowed", "not CONNECT: only https is allowed")
            return None
        m = _TARGET.match(target)
        if m is None:
            self._refuse(conn, "400 Bad Request", "malformed CONNECT target")
            return None
        host, v6, port = m.group(1) or m.group(2), m.group(2), int(m.group(3))
        if port != 443:
            self._refuse(conn, "403 Forbidden", f"port {port} is not allowed (only 443)")
            return None
        if self._allowed is not None and (v6 or host.lower() not in self._allowed):
            self._refuse(conn, "403 Forbidden", f"the host {host[:100]!r} is not allowed here")
            return None

        try:
            answers = [v6] if v6 else self._resolver(host)
        except OSError:
            self._refuse(conn, "502 Bad Gateway", "the name could not be resolved")
            return None
        checked: list[str] = []
        for text in dict.fromkeys(answers):
            try:
                ip = ipaddress.ip_address(text.split("%", 1)[0])
            except ValueError:
                self._refuse(conn, "403 Forbidden", "an answer is not an address")
                return None
            if not is_public(ip):  # one private answer refuses the whole name
                self._refuse(
                    conn, "403 Forbidden", "the name leads to an address that is not public"
                )
                return None
            checked.append(str(ip))
        if not checked:
            self._refuse(conn, "502 Bad Gateway", "the name has no address")
            return None

        upstream = None
        for address in checked[:_MAX_ADDRESSES]:  # the addresses we checked, never the name
            if self._stopped.is_set():  # stopped while the name was resolved
                return None
            try:
                upstream = self._connector(address, 443, CONNECT_SECONDS)
                break
            except OSError:
                continue
        if upstream is None:
            self._refuse(conn, "502 Bad Gateway", "could not connect")
            return None
        made.append(upstream)
        self._track(upstream)
        if self._stopped.is_set():  # stopped while it connected: closed by the caller, unused
            return None
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if rest:  # the client spoke early: pass it on
            upstream.sendall(rest)
        return upstream


def _read_head(conn: socket.socket) -> tuple[str | None, bytes]:
    """The request header (up to the blank line) and any bytes after it. None if it is too big,
    too slow or the client went away."""
    deadline = time.monotonic() + HEAD_SECONDS
    data = b""
    while b"\r\n\r\n" not in data:
        left = deadline - time.monotonic()
        if left <= 0 or len(data) > MAX_HEAD:
            return None, b""
        conn.settimeout(left)
        try:
            chunk = conn.recv(2048)
        except OSError:
            return None, b""
        if not chunk:
            return None, b""
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    if len(head) > MAX_HEAD:
        return None, b""
    return head.decode("latin-1"), rest


def _relay(a: socket.socket, b: socket.socket) -> None:
    # ponytail: one thread per tunnel, so a server that stops reading an upload (`sendall` blocks)
    # also holds up what flows the other way on that connection, for up to IDLE_SECONDS. Chromium
    # opens several connections to a site, so a page still loads; a second thread would fix it.
    a.settimeout(IDLE_SECONDS)
    b.settimeout(IDLE_SECONDS)
    while True:
        ready, _, _ = select.select([a, b], [], [], IDLE_SECONDS)
        if not ready:
            return  # idle too long
        for src in ready:
            data = src.recv(65536)
            if not data:
                return
            (b if src is a else a).sendall(data)


def _reply(conn: socket.socket, status: str) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(
            f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )


def _close(sock: socket.socket) -> None:
    # shutdown first: on Linux, close() alone neither wakes a thread blocked in recv() on the
    # socket nor sends FIN (the blocked call still holds the file); Windows aborts it. (A136)
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()
