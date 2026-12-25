"""Signing in to a service of the list: authorization code with PKCE (Phase 9c Part B, D73).

The server is untrusted. Its address, its sign-in server and the rights asked for are fixed in
`catalogue.py`, every endpoint it names must be on the sign-in server's host, redirects are never
followed, and nothing it sends is quoted in an error. The answer of the browser comes to a
listener on 127.0.0.1 that is open only during the sign-in. Nothing is stored or logged here.

The rules follow AgentForge's `oauth/` (the owner's own project), reduced to one user and a fixed
list: no discovery of who signs in, so a hostile server cannot redirect a login.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import re
import secrets
import socket
import socketserver
import threading
import time
from collections.abc import Callable, Collection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict

from ghost import __version__
from ghost.log import add_secret
from ghost.security.mcp import strict_json, too_deep
from ghost.services.catalogue import Service
from ghost.services.client import Net, public_addresses, token_shaped
from ghost.stoppable import Check, exchange
from ghost.tools.base import ToolError

TIMEOUT_S = 30.0  # one request
SIGN_IN_S = 600.0  # from opening the browser to the answer; `state` lives no longer
MAX_ANSWER = 1 << 16
MAX_CODE = 4096
MAX_LIFETIME_S = 315_360_000  # ten years
_GRANTS = ["authorization_code", "refresh_token"]
_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]+)+")
_CLIENT_ID = re.compile(r"[\x21-\x7e]{1,2048}")
_PAGE = (
    b"<!doctype html><meta charset=utf-8><title>Ghost</title>"
    b"<p>Ghost has the answer. Close this tab and look at Ghost.</p>"
)
Method = Literal["none", "client_secret_basic", "client_secret_post"]


class Grant(BaseModel):
    """What a sign-in gives. Sealed as it is; never shown."""

    model_config = ConfigDict(extra="forbid", strict=True)

    token: str
    refresh: str | None
    expires: int | None  # seconds since 1970; None: the service did not say
    client_id: str
    client_secret: str | None
    auth: Method
    token_endpoint: str
    revocation_endpoint: str | None

    def secrets(self) -> list[str]:
        return [s for s in (self.token, self.refresh, self.client_secret) if s]


def _secret(value: object, what: str) -> str:
    """A secret Ghost can keep and mask: refused otherwise."""
    if not isinstance(value, str) or not token_shaped(value):
        raise ToolError(f"the sign-in server sent no usable {what}")
    add_secret(value)
    return value


def _endpoint(url: object, issuer: str) -> str:
    """`url`, only if it is https on the sign-in server's own host, with nothing else: no user,
    port, query or fragment."""
    host = urlsplit(issuer).netloc
    start = f"https://{host}"
    if isinstance(url, str) and url.startswith(f"{start}/") and _PATH.fullmatch(url[len(start) :]):
        return url
    raise ToolError("the sign-in server names an address that is not its own")


def _send(
    net: Net,
    method: str,
    url: str,
    body: bytes | None,
    headers: dict[str, str],
    check: Check,
    on_send: Callable[[], None] = lambda: None,
) -> tuple[int, bytes]:
    parts = urlsplit(url)
    host = parts.netloc
    deadline = time.monotonic() + TIMEOUT_S

    def read(response: http.client.HTTPResponse) -> tuple[int, bytes]:
        data = response.read(MAX_ANSWER + 1)
        if len(data) > MAX_ANSWER:
            raise ToolError("the sign-in server's answer was too large")
        return response.status, data

    addresses = public_addresses(net, host, check, TIMEOUT_S)
    left = max(0.1, deadline - time.monotonic())
    try:
        return exchange(
            net.open(host, addresses, left + 1),
            parts.path,
            body,
            {"Accept": "application/json", "User-Agent": f"ghost/{__version__}", **headers},
            read,  # a redirect is only a status here: nothing follows it
            check,
            left,
            late="the sign-in server did not answer in time",
            stopped="stopped before it was sent",
            on_send=on_send,
            method=method,
        )
    except ToolError:
        raise
    except Exception as e:  # never its text: it could quote what was sent
        raise ToolError(f"the sign-in server could not be reached ({type(e).__name__})") from None


def _object(status: int, data: bytes, what: str, ok: tuple[int, ...] = (200,)) -> dict[str, Any]:
    if status not in ok:
        raise ToolError(f"{what} (HTTP {status})")
    try:
        value = strict_json(data)
    except ValueError:
        value = None
    if not isinstance(value, dict) or too_deep(value, 8):
        raise ToolError("the sign-in server's answer had an unexpected shape")
    return value


class _Endpoints(BaseModel):
    authorization: str
    token: str
    registration: str
    revocation: str | None
    sends_iss: bool


def _metadata(service: Service, net: Net, check: Check) -> _Endpoints:
    assert service.signin is not None
    issuer = service.signin.issuer
    parts = urlsplit(issuer)
    url = f"https://{parts.netloc}/.well-known/oauth-authorization-server{parts.path.rstrip('/')}"
    found = _object(*_send(net, "GET", url, None, {}, check), "no sign-in details")
    if found.get("issuer") != issuer:
        raise ToolError("the sign-in server is not the one Ghost knows for this service")
    methods = found.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise ToolError("the sign-in server does not take PKCE (S256)")
    revocation = found.get("revocation_endpoint")
    return _Endpoints(
        authorization=_endpoint(found.get("authorization_endpoint"), issuer),
        token=_endpoint(found.get("token_endpoint"), issuer),
        registration=_endpoint(found.get("registration_endpoint"), issuer),
        revocation=None if revocation is None else _endpoint(revocation, issuer),
        sends_iss=found.get("authorization_response_iss_parameter_supported") is True,
    )


def _register(
    service: Service, endpoint: str, redirect_uri: str, net: Net, check: Check
) -> tuple[str, str | None, Method]:
    """(client id, secret, how to show it). Sent once, at every sign-in: the port is new."""
    assert service.signin is not None
    asked = {
        "client_name": "Ghost",
        "redirect_uris": [redirect_uri],
        "grant_types": _GRANTS,
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "application_type": "native",
        "scope": service.signin.scope,
    }
    answer = _send(
        net,
        "POST",
        endpoint,
        json.dumps(asked).encode("ascii"),
        {"Content-Type": "application/json"},
        check,
    )
    got = _object(*answer, "the service did not accept Ghost as a program", (200, 201))
    client_id, secret = got.get("client_id"), got.get("client_secret")
    if not isinstance(client_id, str) or not _CLIENT_ID.fullmatch(client_id):
        raise ToolError("the sign-in server sent no usable client id")
    if secret is not None:
        secret = _secret(secret, "client secret")
    method = got.get("token_endpoint_auth_method") or (
        "none" if secret is None else "client_secret_basic"  # RFC 7591's default
    )
    if method == "none":
        return client_id, None, "none"
    if method not in ("client_secret_basic", "client_secret_post") or secret is None:
        raise ToolError("the sign-in server wants a way of signing in that Ghost does not have")
    return client_id, secret, method


def _as_client(
    net: Net,
    url: str,
    form: dict[str, str],
    client_id: str,
    client_secret: str | None,
    auth: Method,
    check: Check,
    on_send: Callable[[], None] = lambda: None,
) -> tuple[int, bytes]:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if auth == "client_secret_basic":
        assert client_secret is not None
        pair = f"{quote_plus(client_id)}:{quote_plus(client_secret)}".encode("ascii")
        encoded = base64.b64encode(pair).decode("ascii")
        add_secret(encoded)
        headers["Authorization"] = f"Basic {encoded}"
    else:
        form = form | {"client_id": client_id}
        if auth == "client_secret_post":
            assert client_secret is not None
            form["client_secret"] = client_secret
    return _send(net, "POST", url, urlencode(form).encode("ascii"), headers, check, on_send)


def _tokens(answer: tuple[int, bytes]) -> tuple[str, str | None, int | None]:
    got = _object(*answer, "the sign-in server gave no token")
    kind, lifetime, refresh = got.get("token_type"), got.get("expires_in"), got.get("refresh_token")
    if not isinstance(kind, str) or kind.lower() != "bearer":
        raise ToolError("the sign-in server sent no usable token")
    if lifetime is not None and not (type(lifetime) is int and 0 < lifetime <= MAX_LIFETIME_S):
        raise ToolError("the sign-in server's answer had an unexpected shape")
    return (
        _secret(got.get("access_token"), "token"),
        None if refresh is None else _secret(refresh, "refresh token"),
        None if lifetime is None else int(time.time()) + lifetime,
    )


class _Listener(ThreadingHTTPServer):
    """One path on 127.0.0.1, one matching request. Never writes a request down."""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, path: str, state: str) -> None:
        self.path, self.state = path, state
        self.answer: dict[str, list[str]] | None = None
        self.arrived = threading.Event()
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Callback)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no other program shares the port
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)  # without HTTPServer's name lookup

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # a traceback could quote the request, and with it the code


class _Callback(BaseHTTPRequestHandler):
    server: _Listener
    timeout = 10

    def version_string(self) -> str:
        return "ghost"

    def log_message(self, format: str, *args: object) -> None:
        pass  # the request line holds the code and the state

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._reply(code, b"")  # the default page repeats what was sent

    def _reply(self, status: int, body: bytes) -> None:
        self.send_response(status)
        for name, value in (
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Content-Security-Policy", "default-src 'none'"),
            ("Referrer-Policy", "no-referrer"),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Connection", "close"),
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        parts = urlsplit(self.path)
        here = f"127.0.0.1:{server.server_address[1]}"
        if self.headers.get_all("Host") != [here] or parts.path != server.path:
            self._reply(404, b"")
            return
        query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=20)
        given = query.get("state", [])
        if len(given) != 1 or not hmac.compare_digest(given[0].encode(), server.state.encode()):
            self._reply(400, b"")  # not the answer waited for: the sign-in stays open
            return
        with server.lock:
            first, server.answer = server.answer is None, server.answer or query
        if not first:
            self._reply(404, b"")
            return
        try:
            self._reply(200, _PAGE)
        finally:
            server.arrived.set()


def _one(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    if values is None:
        return None
    if len(values) != 1:
        raise ToolError("the answer of the sign-in page had an unexpected shape")
    return values[0]


def sign_in(service: Service, net: Net, open_browser: Callable[[str], bool], check: Check) -> Grant:
    """One sign-in, from the service's details to the tokens. `check` raises to cancel; the
    listener is closed however this ends."""
    assert service.signin is not None
    issuer = service.signin.issuer
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    add_secret(state)
    add_secret(verifier)
    try:
        listener = _Listener(f"/callback/{service.id}", state)
    except OSError as e:
        raise ToolError(f"Ghost cannot listen on 127.0.0.1 ({type(e).__name__})") from None
    thread = threading.Thread(
        target=listener.serve_forever, args=(0.1,), daemon=True, name="ghost-sign-in"
    )
    thread.start()
    try:
        redirect_uri = f"http://127.0.0.1:{listener.server_address[1]}{listener.path}"
        ends = _metadata(service, net, check)
        client_id, client_secret, auth = _register(
            service, ends.registration, redirect_uri, net, check
        )
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": challenge.rstrip(b"=").decode("ascii"),
                "code_challenge_method": "S256",
                "resource": service.url,
                "scope": service.signin.scope,
            }
        )
        check()
        if not open_browser(f"{ends.authorization}?{query}"):
            raise ToolError("no browser could be opened")
        deadline = time.monotonic() + SIGN_IN_S
        while not listener.arrived.wait(0.1):
            check()
            if time.monotonic() > deadline:
                raise ToolError("the sign-in was not finished within 10 minutes")
    finally:
        listener.shutdown()
        listener.server_close()
    check()
    answer = listener.answer or {}
    # `iss` first (RFC 9207): a wrong one is refused; a missing one only where the list allows it
    iss = _one(answer, "iss")
    missing_ok = service.signin.iss_optional and not ends.sends_iss
    if iss != issuer and not (iss is None and missing_ok):
        raise ToolError("the answer did not come from the service's sign-in server")
    code = _one(answer, "code")
    if "error" in answer or not code or len(code) > MAX_CODE or not _CLIENT_ID.fullmatch(code):
        raise ToolError("the sign-in was not allowed on the service's page")
    if token_shaped(code):
        add_secret(code)
    token, refresh, expires = _tokens(
        _as_client(
            net,
            ends.token,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "resource": service.url,
            },
            client_id,
            client_secret,
            auth,
            check,
        )
    )
    return Grant(
        token=token,
        refresh=refresh,
        expires=expires,
        client_id=client_id,
        client_secret=client_secret,
        auth=auth,
        token_endpoint=ends.token,
        revocation_endpoint=ends.revocation,
    )


def renew(
    service: Service, grant: Grant, net: Net, check: Check, on_send: Callable[[], None]
) -> Grant:
    """New tokens for the refresh token. Sent once; the caller never sends it again."""
    assert service.signin is not None and grant.refresh is not None
    token, refresh, expires = _tokens(
        _as_client(
            net,
            _endpoint(grant.token_endpoint, service.signin.issuer),
            {
                "grant_type": "refresh_token",
                "refresh_token": grant.refresh,
                "resource": service.url,
            },
            grant.client_id,
            grant.client_secret,
            grant.auth,
            check,
            on_send,
        )
    )
    # a service that sends no new refresh token keeps the old one
    update = {"token": token, "refresh": refresh or grant.refresh, "expires": expires}
    return grant.model_copy(update=update)


def revoke(service: Service, grant: Grant, net: Net, keep: Collection[str | None] = ()) -> bool:
    """Ask the service to cancel the tokens (RFC 7009). True only if it said it did."""
    assert service.signin is not None
    if grant.revocation_endpoint is None:
        return False
    done = True
    for hint, token in (("refresh_token", grant.refresh), ("access_token", grant.token)):
        if token is None or token in keep:
            continue
        try:
            status, _ = _as_client(
                net,
                _endpoint(grant.revocation_endpoint, service.signin.issuer),
                {"token": token, "token_type_hint": hint},
                grant.client_id,
                grant.client_secret,
                grant.auth,
                lambda: None,
            )
        except ToolError:
            status = None
        done = done and status == 200
    return done
