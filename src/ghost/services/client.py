"""Ghost's own small MCP client (D71): `initialize`, `tools/list` and `tools/call` over HTTPS.

The host name is resolved once per operation, every address must be public, and the connection
goes to a checked address with the host name for TLS. No redirects, no proxy, no cookies. The
server is untrusted: its answers are bounded, parsed strictly and never quoted in an error.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError

from ghost import __version__
from ghost.log import redact
from ghost.security.mcp import strict_json, too_deep
from ghost.stoppable import Check, exchange, wait
from ghost.tools.base import ToolError
from ghost.tools.browser.proxy import is_public, system_resolver

OLD_PROTOCOL, NEW_PROTOCOL = "2025-06-18", "2026-07-28"
TIMEOUT_S = 30.0  # for one operation: initialize, list and call together
MAX_ANSWER = 1 << 20  # bytes of one answer
MAX_TEXT = 64 * 1024  # characters of a result's text
MAX_TOOLS, MAX_PAGES = 200, 10
MAX_DESCRIPTION, MAX_SCHEMA = 8_192, 16_384  # as sent; what is kept of a description is shorter
MAX_SCHEMA_DEPTH = 32  # deeper cannot be saved (A214)
KEPT_DESCRIPTION = 1_000
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_ARGUMENT = re.compile(r"[A-Za-z0-9_.$@:-]{1,64}")
_SESSION = re.compile(r"[\x21-\x7e]{1,512}")
_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}")
_UNSUPPORTED_VERSION, _NO_METHOD = -32022, -32601
# What a token or a sign-in's secret looks like, for everything that takes, saves, sends or masks
# one (A232). Printable ASCII without space, quote and backslash: it goes into a header, and stays
# itself when a log line is written as JSON.
_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]{16,16384}")


def token_shaped(text: str) -> bool:
    """Could this be a token? Only then may it be given to `add_secret`: a mistyped letter would
    be masked in everything Ghost logs, audits and sends from then on (A204)."""
    return _TOKEN.fullmatch(text) is not None


class _Pinned(http.client.HTTPSConnection):
    """Connects to one of the checked addresses; TLS names and checks the host."""

    def __init__(self, host: str, addresses: Sequence[str], timeout: float) -> None:
        self._tls = ssl.create_default_context()
        super().__init__(host, 443, timeout=timeout, context=self._tls)
        self._addresses = tuple(addresses)

    def connect(self) -> None:
        failure: OSError = OSError("no address")
        for address in self._addresses[:4]:
            try:
                sock = socket.create_connection((address, 443), self.timeout)
            except OSError as e:
                failure = e
                continue
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
            return
        raise failure


@dataclass(frozen=True)
class Net:
    """The outside, replaced by fakes in tests."""

    resolve: Callable[[str], Sequence[str]] = system_resolver
    open: Callable[[str, Sequence[str], float], http.client.HTTPConnection] = _Pinned


@dataclass(frozen=True)
class Listed:
    """One tool of a server, bounded and cleaned. Untrusted text."""

    name: str
    description: str
    input_schema: dict[str, Any]
    reads: bool | None  # the server's claims
    destructive: bool | None
    fingerprint: str
    cut: bool  # the description sent was longer than what is kept


class Refused(ToolError):
    """HTTP 401 or 403: the request was not carried out."""


class Unauthorized(Refused):
    """HTTP 401, "who are you": the one refusal a new token can cure (A236)."""


class _Error(BaseModel):
    code: int = Field(ge=-(2**31), lt=2**31)
    data: Any = None


class _Reply(BaseModel):
    result: dict[str, Any] | None = None
    error: _Error | None = None


class _Page(BaseModel):
    tools: list[dict[str, Any]]
    nextCursor: str | None = None


class _Result(BaseModel):
    content: list[dict[str, Any]] = []
    structuredContent: Any = None
    isError: bool = False
    resultType: str | None = None


def clean(text: str) -> str:
    """Without control and invisible characters; line breaks stay."""
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c)[0] != "C")


def _kept(text: str) -> str:
    """Cleaned, and without a token the server may have repeated (A212)."""
    return redact(clean(text))


def _cleaned(value: Any) -> Any:
    if isinstance(value, str):
        return _kept(value)
    if isinstance(value, list):
        return [_cleaned(v) for v in value]
    if isinstance(value, dict):
        return {_kept(k): _cleaned(v) for k, v in value.items()}
    return value


def _listed(tool: dict[str, Any]) -> Listed | None:
    """One entry of the server's list, or None if Ghost cannot offer it."""
    name, description = tool.get("name"), tool.get("description") or ""
    schema, marks = tool.get("inputSchema"), tool.get("annotations") or {}
    if not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(description, str):
        return None
    if not isinstance(schema, dict) or not isinstance(marks, dict):
        return None
    properties, required = schema.get("properties") or {}, schema.get("required") or []
    if not isinstance(properties, dict) or not all(map(_ARGUMENT.fullmatch, properties)):
        return None
    # a required name that is not a property could never be given, and is free text (A211)
    if not isinstance(required, list) or not all(
        isinstance(r, str) and r in properties for r in required
    ):
        return None
    names = " ".join([name, *properties])
    if redact(names) != names or too_deep(schema, MAX_SCHEMA_DEPTH):
        return None
    reads, destructive = (
        v if isinstance(v := marks.get(k), bool) else None
        for k in ("readOnlyHint", "destructiveHint")
    )
    # over what was sent, so that any change is seen, also one in characters that are not shown
    written = json.dumps([name, description, schema, reads, destructive], sort_keys=True)
    if len(description) > MAX_DESCRIPTION or len(written) - len(description) > MAX_SCHEMA:
        return None
    shown = _kept(description)  # redacted before cutting: a cut must not leave half a token
    return Listed(
        name,
        shown[:KEPT_DESCRIPTION],
        _cleaned(schema),
        reads,
        destructive,
        hashlib.sha256(written.encode()).hexdigest(),
        len(shown) > KEPT_DESCRIPTION,
    )


def public_addresses(net: Net, host: str, check: Check, timeout: float) -> list[str]:
    """The addresses of `host`, every one public, looked up once for the connection."""
    found = wait(
        lambda: list(net.resolve(host)),
        check,
        timeout,
        "the service's address could not be looked up in time",
    )
    try:
        public = bool(found) and all(is_public(ipaddress.ip_address(a)) for a in found)
    except ValueError:
        public = False
    if not public:  # one private answer refuses the whole name
        raise ToolError("the service's name does not lead to a public address")
    return found


class Session:
    """One operation against one server. `sent` turns True when a `tools/call` may have reached
    it: from then on nothing is known if the answer is lost."""

    def __init__(self, url: str, token: str | None, net: Net, check: Check = lambda: None) -> None:
        parts = urlsplit(url)
        self.host, self.path = parts.hostname or "", parts.path or "/"
        self._token, self._net, self._check = token, net, check
        self._deadline = time.monotonic() + TIMEOUT_S
        self._addresses: list[str] | None = None
        self._id = 0
        self._session: str | None = None
        self._version: str | None = None  # negotiated, sent as a header
        self._new = False
        self._ready = False
        self.sent = False
        self.left_out = 0  # tools of the last list that Ghost cannot use

    @property
    def token(self) -> str | None:
        return self._token

    def _left(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise ToolError(f"the service did not answer within {TIMEOUT_S:.0f}s")
        return left

    def _resolve(self) -> list[str]:
        if self._addresses is None:
            self._addresses = public_addresses(self._net, self.host, self._check, self._left())
        return self._addresses

    # -- the wire ---------------------------------------------------------------------------

    def _post(self, method: str, params: dict[str, Any], *, notify: bool = False) -> _Reply:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"ghost/{__version__}",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._new:
            params = params | {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": NEW_PROTOCOL,
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "ghost",
                        "version": __version__,
                    },
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            }
            headers["MCP-Protocol-Version"] = NEW_PROTOCOL
            headers["Mcp-Method"] = method
            if method == "tools/call":
                headers["Mcp-Name"] = params["name"]
        elif self._version:
            headers["MCP-Protocol-Version"] = self._version
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        want = None
        if not notify:
            self._id += 1
            message["id"] = want = self._id
        message["params"] = params
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")

        def sending() -> None:
            if method == "tools/call":
                self.sent = True

        addresses, left = self._resolve(), self._left()
        try:
            return exchange(
                self._net.open(self.host, addresses, left + 1),  # our own limit comes first
                self.path,
                body,
                headers,
                lambda response: self._read(response, want),
                self._check,
                left,
                late=f"the service did not answer within {TIMEOUT_S:.0f}s",
                stopped="stopped before it was sent",
                on_send=sending,
            )
        except ToolError:
            raise
        except Exception as e:  # never its text: a bad header value would quote the token
            raise ToolError(f"the service could not be reached ({type(e).__name__})") from None

    def _read(self, response: http.client.HTTPResponse, want: int | None) -> _Reply:
        status = response.status
        if _SESSION.fullmatch(session := response.getheader("Mcp-Session-Id") or ""):
            self._session = session
        if status in (401, 403):
            refused = Unauthorized if status == 401 else Refused
            if self._token:
                raise refused("the service refused the token (or its rights): connect again")
            raise refused(f"the service refused the request (HTTP {status})")
        if want is None:
            if status >= 300:
                raise ToolError(f"the service answered HTTP {status}")
            return _Reply()
        kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        if kind == "text/event-stream" and status == 200:
            return self._events(response, want)
        data = response.read(MAX_ANSWER + 1)
        if len(data) > MAX_ANSWER:
            raise ToolError("the service's answer was larger than 1 MiB")
        try:
            message = strict_json(data)
            reply = self._message(message, want)
        except (ValueError, ValidationError):
            reply = None
        # an error reply may come with an HTTP error status; anything else then is the status
        if reply is None or (status != 200 and reply.error is None):
            if status != 200:
                raise ToolError(f"the service answered HTTP {status}")  # also a redirect
            raise ToolError("the service's answer had an unexpected shape")
        return reply

    def _events(self, response: http.client.HTTPResponse, want: int) -> _Reply:
        left, data = MAX_ANSWER, []
        while True:
            line = response.readline(left + 1)
            left -= len(line)
            if left < 0:
                raise ToolError("the service's answer was larger than 1 MiB")
            text = line.rstrip(b"\r\n")
            if text.startswith(b"data:"):
                data.append(text[5:].removeprefix(b" "))
            elif not text:  # the end of one event; one with no data is ignored
                if any(data):
                    try:
                        reply = self._message(strict_json(b"\n".join(data)), want)
                    except (ValueError, ValidationError):
                        raise ToolError("the service's answer had an unexpected shape") from None
                    if reply is not None:
                        return reply
                data = []
            if not line:
                raise ToolError("the service closed the connection without an answer")

    @staticmethod
    def _message(message: Any, want: int) -> _Reply | None:
        """The answer to request `want`, or None for a notification."""
        if not isinstance(message, dict):
            raise ValueError("not a message")
        if "method" in message:
            if "id" in message:  # the server wants something of Ghost: it gets nothing
                raise ToolError("the service asked Ghost for something, so the call was ended")
            return None
        if message.get("id") != want and not (message.get("id") is None and "error" in message):
            raise ToolError("the service answered another request than the one sent")
        reply = _Reply.model_validate(message)
        if (reply.result is None) == (reply.error is None):
            raise ValueError("neither a result nor an error")
        return reply

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._start()
        reply = self._post(method, params)
        if reply.error is not None:
            raise ToolError(f"the service reported an error (code {reply.error.code})")
        assert reply.result is not None
        return reply.result

    def _start(self) -> None:
        if self._ready:
            return
        reply = self._post(
            "initialize",
            {
                "protocolVersion": OLD_PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "ghost", "version": __version__},
            },
        )
        if error := reply.error:
            supported = error.data.get("supported") if isinstance(error.data, dict) else None
            only_new = error.code == _NO_METHOD or (
                error.code == _UNSUPPORTED_VERSION
                and isinstance(supported, list)
                and NEW_PROTOCOL in supported
            )
            if not only_new:
                raise ToolError(f"the service refused to start (code {error.code})")
            self._new, self._session = True, None
        else:
            version = (reply.result or {}).get("protocolVersion")
            if not isinstance(version, str) or not _VERSION.fullmatch(version):
                raise ToolError("the service's answer had an unexpected shape")
            if version >= NEW_PROTOCOL:
                self._new, self._session = True, None
            else:
                self._version = version
                self._post("notifications/initialized", {}, notify=True)
        self._ready = True

    # -- the two requests -------------------------------------------------------------------

    def list_tools(self) -> list[Listed]:
        found: dict[str, Listed] = {}
        seen, cursor = 0, None
        for _ in range(MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            try:
                page = _Page.model_validate(self._request("tools/list", params))
            except ValidationError:
                raise ToolError("the service's list of tools had an unexpected shape") from None
            seen += len(page.tools)
            if seen > MAX_TOOLS:
                break
            for entry in page.tools:
                if (tool := _listed(entry)) is None:
                    continue
                if tool.name in found:
                    raise ToolError("the service lists one tool name twice")
                found[tool.name] = tool
            cursor = page.nextCursor
            if not cursor:
                self.left_out = seen - len(found)
                return list(found.values())
        raise ToolError(f"the service lists more than {MAX_TOOLS} tools")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """(what came back, did the service call it an error). Text only, with any saved token
        removed."""
        try:
            result = _Result.model_validate(
                self._request("tools/call", {"name": name, "arguments": arguments})
            )
        except ValidationError:
            raise ToolError("the service's answer had an unexpected shape") from None
        if result.resultType not in (None, "complete"):
            raise ToolError("the service asked Ghost for something, so the call was ended")
        parts = []
        for block in result.content:
            text = block.get("text")
            if block.get("type") == "text" and isinstance(text, str):
                parts.append(text)
            else:
                parts.append("[a part that is not text was left out]")
        if not parts and result.structuredContent is not None:
            parts.append(json.dumps(result.structuredContent, ensure_ascii=False))
        # redacted before cutting: a cut must not leave half a token
        text = redact(clean("\n".join(parts)))
        out: dict[str, Any] = {"text": text[:MAX_TEXT]}
        if len(text) > MAX_TEXT:
            out["truncated"] = True
        return out, result.isError
