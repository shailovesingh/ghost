"""The network filter (tools/browser/proxy.py): only `CONNECT host:443`, only public addresses, the
address that was checked is the address that is used, and everything is bounded. The tests use real
loopback sockets and a fake resolver and connector, so no real network is touched."""

import contextlib
import ipaddress
import socket
import threading
import time

import pytest

from ghost.tools.browser import proxy as proxy_module
from ghost.tools.browser.proxy import FilterProxy, is_public, tcp_connector

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "1.1.1.1",
        PUBLIC,
        "2606:4700:4700::1111",
        "::ffff:8.8.8.8",  # IPv4-mapped, public inside
        "64:ff9b::808:808",  # NAT64 of 8.8.8.8
        "2002:808:808::1",  # 6to4 of 8.8.8.8
    ],
)
def test_public_addresses(address):
    assert is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "169.254.169.254",  # link-local: the cloud metadata address
        "100.64.0.1",  # shared address space
        "0.0.0.0",
        "224.0.0.1",
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        "192.0.2.1",
        "198.51.100.1",
        "203.0.113.1",
        "198.18.0.1",
        "192.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "ff02::1",
        "2001:db8::1",
        "fec0::1",  # site-local
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:7f00:1",
        "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "64:ff9b:1::1",  # local-use NAT64
        "2002:7f00:1::1",  # 6to4 of 127.0.0.1
        "2002:c0a8:101::1",  # 6to4 of 192.168.1.1
        "2001::1",  # Teredo
        "::7f00:1",  # IPv4-compatible
        "::a00:1",
    ],
)
def test_non_public_addresses(address):
    assert not is_public(ipaddress.ip_address(address))


# --- a proxy with real loopback sockets ------------------------------------------------------


class Echo:
    """A local server that echoes what it receives. It stands in for 'the public site'."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(conn,), daemon=True).start()

    @staticmethod
    def _echo(conn):
        with conn:
            while data := conn.recv(4096):
                conn.sendall(data.upper())

    def close(self):
        # shutdown first: on Linux close() does not wake the thread blocked in accept() (A136)
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


class Harness:
    def __init__(self, answers):
        self.echo = Echo()
        self.answers = answers  # host -> list of addresses, or an exception, or a callable
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []
        self.proxy = FilterProxy(resolver=self._resolve, connector=self._connect, **{})
        self.port = self.proxy.start()

    def _resolve(self, host):
        self.resolved.append(host)
        answer = self.answers[host]
        if isinstance(answer, Exception):
            raise answer
        return answer(len(self.resolved)) if callable(answer) else answer

    def _connect(self, address, port, timeout):
        self.connected.append((address, port))
        return socket.create_connection(("127.0.0.1", self.echo.port), timeout)

    def talk(self, payload: bytes, read=4096, wait=2.0) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=wait) as s:
            s.sendall(payload)
            try:
                return s.recv(read)
            except (TimeoutError, ConnectionError):
                return b""

    def close(self):
        self.proxy.stop()
        self.echo.close()


@pytest.fixture
def harness(loopback):
    made = []

    def make(answers):
        h = Harness(answers)
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()


def connect_line(host, port=443):
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


def test_a_public_name_is_tunnelled_to_the_address_that_was_checked(harness):
    h = harness({"shop.example": [PUBLIC]})
    with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:
        s.sendall(connect_line("shop.example"))
        assert s.recv(4096).startswith(b"HTTP/1.1 200")
        s.sendall(b"hello")
        assert s.recv(4096) == b"HELLO"  # the echo server answered through the tunnel
    # one lookup, and the connection used the checked address, not the name
    assert h.resolved == ["shop.example"]
    assert h.connected == [(PUBLIC, 443)]


def test_data_sent_with_the_connect_request_is_passed_on(harness):
    h = harness({"shop.example": [PUBLIC]})
    with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:
        s.sendall(connect_line("shop.example") + b"early")
        # the 200 and the echo may come in one read or in two (A315): read until both are here
        got = b""
        while not got.endswith(b"EARLY") and (chunk := s.recv(4096)):
            got += chunk
        assert got.startswith(b"HTTP/1.1 200") and got.endswith(b"\r\n\r\nEARLY")


@pytest.mark.parametrize(
    "answers",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["192.168.0.1"],
        ["169.254.169.254"],
        ["::1"],
        ["fe80::1%12"],
        ["::ffff:127.0.0.1"],
        ["64:ff9b::7f00:1"],
        ["2002:7f00:1::1"],
        ["0.0.0.0"],
        [PUBLIC, "10.0.0.1"],  # one public and one private answer: the whole name is refused
        ["10.0.0.1", PUBLIC],
        [PUBLIC, "::1"],
        ["not an address"],
    ],
)
def test_a_name_with_any_non_public_answer_is_refused(harness, answers):
    h = harness({"shop.example": answers})
    assert h.talk(connect_line("shop.example")).startswith(b"HTTP/1.1 403")
    assert h.connected == []  # never connected
    assert h.proxy.refusals


def test_a_name_whose_answer_changes_between_check_and_use_is_not_asked_twice(harness):
    # The first (and only) answer is public; any second lookup would say 127.0.0.1.
    h = harness({"shop.example": lambda n: [PUBLIC] if n == 1 else ["127.0.0.1"]})
    with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:
        s.sendall(connect_line("shop.example"))
        assert s.recv(4096).startswith(b"HTTP/1.1 200")
    assert h.resolved == ["shop.example"]
    assert h.connected == [(PUBLIC, 443)]


def test_ip_literals_are_checked_like_names(harness):
    h = harness({"127.0.0.1": ["127.0.0.1"], "0x7f.1": ["127.0.0.1"], "8.8.8.8": ["8.8.8.8"]})
    for host in ("127.0.0.1", "0x7f.1", "[::1]", "[::ffff:10.0.0.1]", "[fe80::1]"):
        assert h.talk(connect_line(host)).startswith(b"HTTP/1.1 403"), host
    assert h.connected == []
    with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:
        s.sendall(connect_line("8.8.8.8"))
        assert s.recv(4096).startswith(b"HTTP/1.1 200")
    assert h.connected == [("8.8.8.8", 443)]


@pytest.mark.parametrize("port", [80, 8443, 22, 25, 0, 1, 444, 4430])
def test_only_port_443(harness, port):
    h = harness({"shop.example": [PUBLIC]})
    assert h.talk(connect_line("shop.example", port)).startswith(b"HTTP/1.1 403")
    assert h.resolved == [] and h.connected == []  # refused before any lookup


@pytest.mark.parametrize(
    "payload",
    [
        b"GET http://shop.example/ HTTP/1.1\r\nHost: shop.example\r\n\r\n",  # plain http
        b"GET / HTTP/1.1\r\n\r\n",
        b"POST http://shop.example/ HTTP/1.1\r\n\r\n",
        b"get http://shop.example/ HTTP/1.1\r\n\r\n",
        b"connect shop.example:443 HTTP/1.1\r\n\r\n",  # method is case sensitive
    ],
)
def test_anything_but_connect_is_refused(harness, payload):
    h = harness({"shop.example": [PUBLIC]})
    assert h.talk(payload).startswith(b"HTTP/1.1 405")
    assert h.connected == []


@pytest.mark.parametrize(
    "payload",
    [
        b"\r\n\r\n",
        b"garbage\r\n\r\n",
        b"CONNECT\r\n\r\n",
        b"CONNECT shop.example HTTP/1.1\r\n\r\n",  # no port
        b"CONNECT shop.example:443\r\n\r\n",  # no version
        b"CONNECT shop.example:443 SPDY/3\r\n\r\n",
        b"CONNECT :443 HTTP/1.1\r\n\r\n",
        b"CONNECT shop.example:443:443 HTTP/1.1\r\n\r\n",
        b"CONNECT sh op.example:443 HTTP/1.1\r\n\r\n",
        b"CONNECT shop.example:99999999 HTTP/1.1\r\n\r\n",
        b"CONNECT shop.example/x:443 HTTP/1.1\r\n\r\n",
        b"CONNECT [zzz]:443 HTTP/1.1\r\n\r\n",
        b"CONNECT " + b"a" * 300 + b":443 HTTP/1.1\r\n\r\n",
    ],
)
def test_malformed_requests_are_refused(harness, payload):
    h = harness({"shop.example": [PUBLIC]})
    reply = h.talk(payload)
    assert reply.startswith((b"HTTP/1.1 400", b"HTTP/1.1 405", b"HTTP/1.1 403", b"HTTP/1.1 431"))
    assert h.connected == []


def test_resolution_failures(harness):
    h = harness({"gone.example": OSError("no such host"), "empty.example": []})
    assert h.talk(connect_line("gone.example")).startswith(b"HTTP/1.1 502")
    assert h.talk(connect_line("empty.example")).startswith(b"HTTP/1.1 502")
    assert h.connected == []


def test_an_oversized_header_is_refused_without_reading_it_all(harness):
    h = harness({"shop.example": [PUBLIC]})
    big = b"CONNECT shop.example:443 HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n"
    # the 431 can be lost when the connection is reset with unread data: either way it is refused
    h.talk(big)
    time.sleep(0.2)
    assert "no complete request header" in h.proxy.refusals
    assert h.connected == []


def test_a_header_that_never_ends_is_dropped_after_the_time_limit(harness, monkeypatch):
    monkeypatch.setattr(proxy_module, "HEAD_SECONDS", 0.4)
    h = harness({"shop.example": [PUBLIC]})
    start = time.monotonic()
    with socket.create_connection(("127.0.0.1", h.port), timeout=5) as s:
        s.sendall(b"CONNECT shop.example:443 HTTP/1.1\r\n")  # and nothing more
        reply = s.recv(4096)
    assert reply.startswith(b"HTTP/1.1 431")
    assert time.monotonic() - start < 3


def test_the_connection_limit(loopback):
    echo = Echo()
    proxy = FilterProxy(
        resolver=lambda host: [PUBLIC],
        connector=lambda a, p, t: socket.create_connection(("127.0.0.1", echo.port), t),
        max_connections=2,
    )
    port = proxy.start()
    held = []
    try:
        for _ in range(2):  # two clients that connect and say nothing hold both slots
            s = socket.create_connection(("127.0.0.1", port), timeout=3)
            s.sendall(b"CONNECT shop")
            held.append(s)
        time.sleep(0.3)
        third = socket.create_connection(("127.0.0.1", port), timeout=3)
        assert third.recv(4096).startswith(b"HTTP/1.1 503")  # answered at once, nothing read
        third.close()
    finally:
        for s in held:
            s.close()
        proxy.stop()
        echo.close()


def test_a_slot_is_free_again_after_a_connection_ends(harness):
    h = harness({"shop.example": [PUBLIC]})
    for _ in range(80):  # more than the 64 slots, one after the other
        with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:
            s.sendall(connect_line("shop.example"))
            assert s.recv(4096).startswith(b"HTTP/1.1 200")


def test_stop_closes_open_tunnels_and_does_not_wait(harness):
    h = harness({"shop.example": [PUBLIC]})
    s = socket.create_connection(("127.0.0.1", h.port), timeout=5)
    s.sendall(connect_line("shop.example"))
    assert s.recv(4096).startswith(b"HTTP/1.1 200")  # an idle tunnel
    start = time.monotonic()
    h.proxy.stop()
    assert time.monotonic() - start < 3
    s.settimeout(3)
    with contextlib.suppress(ConnectionError):  # a reset also means closed from our side
        assert s.recv(4096) == b""
    s.close()
    h.proxy.stop()  # twice is fine


def test_close_shuts_a_socket_down_before_closing_it_and_ignores_errors():
    """A136: on Linux a plain close() leaves a thread blocked in recv() asleep and sends no FIN, so
    `stop()` did not close open tunnels. The Windows run cannot show that, so check the order."""
    from ghost.tools.browser.proxy import _close

    calls: list[str] = []

    class Sock:
        def shutdown(self, how):
            calls.append(f"shutdown{how}")
            raise OSError("not connected")  # a shutdown that fails must not stop the close

        def close(self):
            calls.append("close")

    _close(Sock())  # type: ignore[arg-type]
    assert calls == [f"shutdown{socket.SHUT_RDWR}", "close"]


def test_stop_without_start_and_stop_twice_do_not_raise():
    p = FilterProxy()
    p.stop()
    p.stop()


def test_a_crash_in_one_connection_does_not_reach_the_caller_or_stderr(harness, capsys):
    def boom(address, port, timeout):
        raise RuntimeError("connector bug")

    h = harness({"shop.example": [PUBLIC]})
    h.proxy._connector = boom
    reply = h.talk(connect_line("shop.example"))
    assert reply == b"" or reply.startswith(b"HTTP/1.1 5")  # closed or a 5xx, never a hang
    assert capsys.readouterr().err == ""  # socketserver's default would print a traceback
    h.proxy._connector = lambda a, p, t: socket.create_connection(("127.0.0.1", h.echo.port), t)
    with socket.create_connection(("127.0.0.1", h.port), timeout=10) as s:  # still serving
        s.sendall(connect_line("shop.example"))
        assert s.recv(4096).startswith(b"HTTP/1.1 200")


def test_the_connector_that_fails_gives_a_502_and_tries_the_next_address(loopback):
    echo = Echo()
    tried = []

    def connector(address, port, timeout):
        tried.append(address)
        if address == PUBLIC:
            raise OSError("unreachable")
        return socket.create_connection(("127.0.0.1", echo.port), timeout)

    proxy = FilterProxy(resolver=lambda host: [PUBLIC, "8.8.4.4"], connector=connector)
    port = proxy.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.sendall(connect_line("shop.example"))
            assert s.recv(4096).startswith(b"HTTP/1.1 200")
        assert tried == [PUBLIC, "8.8.4.4"]
    finally:
        proxy.stop()
        echo.close()


def test_the_default_connector_connects_and_cleans_up(loopback):
    echo = Echo()
    sock = tcp_connector("127.0.0.1", echo.port, 2)
    sock.sendall(b"abc")
    assert sock.recv(10) == b"ABC"
    sock.close()
    echo.close()
    with pytest.raises(OSError):
        tcp_connector("127.0.0.1", echo.port, 1)  # nothing listens any more


def test_both_ends_of_a_tunnel_are_tracked_so_stop_can_close_them(harness):
    """A45: the outgoing connection must be closed by `stop()` too, not only the browser's."""
    h = harness({"shop.example": [PUBLIC]})
    s = socket.create_connection(("127.0.0.1", h.port), timeout=5)
    s.sendall(connect_line("shop.example"))
    assert s.recv(4096).startswith(b"HTTP/1.1 200")
    with h.proxy._lock:
        tracked = list(h.proxy._open)
    assert len(tracked) == 2  # the browser's connection and the one to the site
    h.proxy.stop()
    assert all(sock.fileno() == -1 for sock in tracked)  # stop() closed both itself
    s.close()
