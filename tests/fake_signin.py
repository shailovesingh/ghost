"""A made-up sign-in server and browser (9c Part B): no network but Ghost's own listener on
127.0.0.1. `FakeSignIn.handle` answers the metadata, registration, token and revocation requests
for every sign-in host; `FakeSignIn.browse` is the owner allowing Ghost on the service's page."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from conftest import _REAL_CONNECT

NAMES = ("authorize", "token", "register", "revoke")


def get(port: int, target: str, host: str | None = None, method: str = "GET") -> bytes:
    """One request to 127.0.0.1, whatever the default suite's socket block says."""
    with socket.socket() as sock:
        sock.settimeout(5)
        _REAL_CONNECT(sock, ("127.0.0.1", port))
        head = f"{method} {target} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\n"
        sock.sendall(f"{head}Connection: close\r\n\r\n".encode("ascii"))
        answer = b""
        while chunk := sock.recv(4096):
            answer += chunk
        return answer


class FakeSignIn:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str, dict[str, str], str]] = []
        self.opened: list[str] = []  # the addresses a browser was asked to open
        self.answers: list[bytes] = []  # what Ghost's listener replied
        self.metadata: dict[str, Any] = {}  # fields laid over the usual details
        self.registration: dict[str, Any] = {}  # fields laid over the usual reply
        self.expires_in: int | None = 3600
        self.rotate = True
        self.pad = 0  # tokens of at least this many characters
        self.kind = "Bearer"
        self.resource = ""  # what the last sign-in was for: every token request must name it
        self.client: tuple[str, str | None] = ("none", None)  # as registered: (method, secret)
        self.client_id = "client-1"
        self.send_iss: bool | str = True  # a str: that `iss`
        self.refused = False  # the owner says no on the page
        self.on: dict[str, Callable[[dict[str, str]], tuple[int, dict, bytes]]] = {}
        # what the browser does with the callback: (port, path, query) -> None
        self.visit: Callable[[int, str, dict[str, str]], None] | None = None
        self.issued: list[str] = []  # every secret this server or the browser handed out
        self.access: list[str] = []
        self.refresh: str | None = None  # the one refresh token that still works
        self.revoked: list[str] = []
        self.reused = False  # an old refresh token was shown again
        self._pkce: dict[str, tuple[str, str]] = {}  # code -> (challenge, redirect_uri)
        self._n = 0
        self._lock = threading.Lock()

    def _new(self, kind: str) -> str:
        with self._lock:
            self._n += 1
            value = f"made-up-{kind}-{self._n:04d}-0123456789".ljust(
                self.pad if kind != "code" else 0, "x"
            )
        self.issued.append(value)
        return value

    # -- the browser -------------------------------------------------------------------------

    def browse(self, url: str) -> bool:
        self.opened.append(url)
        parts = urlsplit(url)
        asked = {k: v[0] for k, v in parse_qs(parts.query).items()}
        back = urlsplit(asked["redirect_uri"])
        code = self._new("code")
        self._pkce[code] = (asked["code_challenge"], asked["redirect_uri"])
        self.issued.append(asked["state"])
        self.resource = asked["resource"]
        query = {"code": code, "state": asked["state"]}
        if self.send_iss:
            issuer = f"https://{parts.netloc}{parts.path.removesuffix('/authorize')}"
            query["iss"] = issuer if self.send_iss is True else self.send_iss
        if self.refused:
            query = query | {"error": "access_denied", "error_description": code}
            del query["code"]
        if self.visit:
            self.visit(back.port, back.path, query)
        else:
            self.answers.append(get(back.port, f"{back.path}?{urlencode(query)}"))
        return True

    # -- the server ----------------------------------------------------------------------------

    def handle(
        self, host: str, method: str, path: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {k.lower(): v for k, v in headers.items()}
        text = (body or b"").decode()
        self.requests.append((host, method, path, headers, text))
        what = "metadata" if path.startswith("/.well-known/") else path.rsplit("/", 1)[-1]
        form = {k: v[0] for k, v in parse_qs(text).items()} if what in ("token", "revoke") else {}
        if what in self.on:
            return self.on[what](form)
        if what == "metadata":
            prefix = path.removeprefix("/.well-known/oauth-authorization-server")
            base = f"https://{host}{prefix}"
            found = {
                "issuer": base,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "registration_endpoint": f"{base}/register",
                "revocation_endpoint": f"{base}/revoke",
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": host
                in ("mcp.notion.com", "mcp.linear.app"),
            }
            return _json(found | self.metadata)
        if what == "register":
            reply = json.loads(text) | {"client_id": "client-1"} | self.registration
            secret = reply.get("client_secret")
            if secret:
                self.issued.append(secret)
            # RFC 7591: a secret without a stated method means `client_secret_basic`
            method = self.registration.get("token_endpoint_auth_method")
            self.client = (method or ("client_secret_basic" if secret else "none"), secret)
            self.client_id = reply["client_id"]
            if secret and not method:
                del reply["token_endpoint_auth_method"]
            return _json(reply, 201)
        if not self._known_client(headers, form):
            return _json({"error": "invalid_client"}, 401)
        if what == "revoke":
            self.revoked.append(form["token"])
            return 200, {}, b""
        return self._token(form)

    def _known_client(self, headers: dict[str, str], form: dict[str, str]) -> bool:
        """The client shows itself the way it registered, and only that way."""
        method, secret = self.client
        client = self.client_id
        basic = base64.b64encode(f"{client}:{secret}".encode()).decode()
        shown = (headers.get("authorization"), form.get("client_id"), form.get("client_secret"))
        wanted = {
            "none": (None, client, None),
            "client_secret_post": (None, client, secret),
            "client_secret_basic": (f"Basic {basic}", None, None),
        }
        return shown == wanted[method]

    def _token(self, form: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        if form.get("resource") != self.resource:
            return _json({"error": "invalid_target"}, 400)
        if form["grant_type"] == "authorization_code":
            challenge, redirect = self._pkce.pop(form["code"], ("", ""))
            verifier = form["code_verifier"]
            self.issued.append(verifier)
            digest = hashlib.sha256(verifier.encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != challenge:
                return _json({"error": "invalid_grant"}, 400)
            if form["redirect_uri"] != redirect:
                return _json({"error": "invalid_grant"}, 400)
        elif form["refresh_token"] != self.refresh:
            self.reused = True
            return _json({"error": "invalid_grant"}, 400)
        reply: dict[str, Any] = {"access_token": self._new("access"), "token_type": self.kind}
        self.access.append(reply["access_token"])
        if self.rotate or form["grant_type"] == "authorization_code":
            reply["refresh_token"] = self.refresh = self._new("refresh")
        if self.expires_in is not None:
            reply["expires_in"] = self.expires_in
        return _json(reply)


def _json(value: Any, status: int = 200) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(value).encode()
