"""The owner's connections: `data/connections.json` and the tokens in it (9c).

Only the owner connects, ticks and disconnects (the console or the page), never a tool, and not
while a task runs. The one change a task makes is to switch a tool off that the service changed.
The token is encrypted with DPAPI together with the address it was saved for, so an edited
address in the file does not get it. A damaged file connects to nothing and is never written over.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ghost import platform
from ghost.log import add_secret
from ghost.services.catalogue import CATALOGUE
from ghost.services.client import Listed, Net, Session
from ghost.storage import AuditLog
from ghost.tools.base import ToolError

FILE = "connections.json"
MAX_CONNECTIONS = 20
_HOST = re.compile(
    r"(?=.{4,100}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"
)
_PATH = re.compile(r"(?:/[A-Za-z0-9._~%!$&'()*+,;=:@-]*){0,20}")
# printable ASCII without space, quote and backslash: it goes into a header, and stays itself
# when a log line is written as JSON
_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]{16,4096}")


def token_shaped(text: str) -> bool:
    """Could this be a token? Only then may it be given to `add_secret`: a mistyped letter would
    be masked in everything Ghost logs, audits and sends from then on (A204)."""
    return _TOKEN.fullmatch(text) is not None


class ServiceError(Exception):
    """Cannot connect, tick or disconnect. The message is safe to show."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SavedTool(_Strict):
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")
    description: str
    input_schema: dict[str, Any]
    reads: bool | None
    destructive: bool | None
    fingerprint: str
    ticked: bool = False
    changed: bool = False  # the service changed it: off until the owner ticks it again
    cut: bool = False  # the service sent a longer description than is kept
    unusable: bool = False  # gone, or in a form Ghost cannot use: cannot be ticked

    @field_validator("input_schema")
    @classmethod
    def _usable(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """`properties` is an object and `required` a list of names for every reader, also from
        a server or a saved file that wrote `null` (A219)."""
        properties, required = schema.get("properties"), schema.get("required")
        return schema | {
            "properties": properties if isinstance(properties, dict) else {},
            "required": [r for r in required if isinstance(r, str)]
            if isinstance(required, list)
            else [],
        }

    @property
    def claim(self) -> str:
        if self.destructive or self.reads is False:
            return "may change or delete"
        return "only reads" if self.reads else "may change something"


class Connection(_Strict):
    service: str
    id: str = Field(pattern=r"^[0-9a-f]{8}$")  # new at every connection: a yes is bound to it
    url: str
    token: str | None  # DPAPI, base64
    tools: list[SavedTool]
    left_out: int = 0  # tools of the service that Ghost cannot use

    @property
    def name(self) -> str:
        known = CATALOGUE.get(self.service)
        return known.name if known else self.service

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or "?"

    def tool(self, name: str) -> SavedTool | None:
        return next((t for t in self.tools if t.name == name), None)


class _File(_Strict):
    connections: list[Connection] = Field(max_length=MAX_CONNECTIONS)


def own_url(raw: str) -> tuple[str, str]:
    """(address, host) of the owner's own server: HTTPS, port 443, a host name."""
    bad = ServiceError(
        "use the address of a server: https://host.name/path (port 443, a host name, no number "
        "address, nothing after ? or #)"
    )
    try:
        parts = urlsplit(raw.strip())
        port = parts.port
    except ValueError:
        raise bad from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or port not in (None, 443)
        or parts.username is not None
        or "?" in raw
        or "#" in raw
        or not _HOST.fullmatch(host)
        or not _PATH.fullmatch(parts.path)
    ):
        raise bad
    return f"https://{host}{parts.path or '/'}", host


def _checked(connection: Connection) -> Connection | None:
    """A catalogue service always has the catalogue's address; an own server a valid one that
    names it. Anything else in the file is not used."""
    if known := CATALOGUE.get(connection.service):
        return connection.model_copy(update={"url": known.url})
    try:
        url, host = own_url(connection.url)
    except ServiceError:
        return None
    return connection if (url, host) == (connection.url, connection.service) else None


def read(data_dir: Path) -> tuple[list[Connection], str | None]:
    """(the connections, a warning)."""
    path = data_dir / FILE
    try:
        stored = _File.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError):
        return [], f"{path} is damaged or unreadable: no service is connected"
    return [c for raw in stored.connections if (c := _checked(raw)) is not None], None


def connected(data_dir: Path) -> list[str]:
    return sorted(c.service for c in read(data_dir)[0])


class Services:
    """The store and the network, as the host uses them. `net`, `protect` and `unprotect` are
    replaced by fakes in tests."""

    def __init__(
        self,
        data_dir: Path,
        *,
        net: Net | None = None,
        protect: Callable[[bytes], bytes] | None = None,
        unprotect: Callable[[bytes], bytes] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.net = net or Net()
        self._protect = protect or platform.protect_data
        self._unprotect = unprotect or platform.unprotect_data

    # -- reading ----------------------------------------------------------------------------

    def all(self) -> list[Connection]:
        return read(self.data_dir)[0]

    def get(self, service: str) -> Connection | None:
        return next((c for c in self.all() if c.service == service), None)

    def token(self, connection: Connection) -> str | None:
        """The token, only for the address it was saved for. Known to `redact` from now on."""
        if connection.token is None:
            return None
        try:
            saved = json.loads(self._unprotect(base64.b64decode(connection.token, validate=True)))
            url, token = saved["url"], saved["token"]
            if url != connection.url or not token_shaped(token):
                raise ValueError("saved for another address")
        except (ValueError, TypeError, KeyError, OSError, NotImplementedError):
            raise ToolError(
                "the saved token cannot be read: disconnect the service and connect it again"
            ) from None
        add_secret(token)
        return token

    def register_secrets(self) -> None:
        """Every saved token is masked from the start of a task, not only once it is used."""
        for connection in self.all():
            with contextlib.suppress(ToolError):  # unreadable: it cannot be sent either
                self.token(connection)

    def session(self, connection: Connection, check: Callable[[], None]) -> Session:
        return Session(connection.url, self.token(connection), self.net, check)

    # -- the owner's changes ----------------------------------------------------------------

    def _listed_for_change(self) -> list[Connection]:
        connections, warning = read(self.data_dir)
        if warning:
            raise ServiceError(f"{warning}. Nothing was changed: repair or delete that file first")
        return connections

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Held from reading the file to writing it: the page and the console are two processes."""
        for _ in range(40):
            if handle := platform.try_lock_file(self.data_dir / f"{FILE}.lock"):
                with handle:
                    yield
                return
            time.sleep(0.05)
        raise ServiceError("the connections are being changed elsewhere: try again")

    def _others(self, service: str) -> list[Connection]:
        others = [c for c in self._listed_for_change() if c.service != service]
        if len(others) >= MAX_CONNECTIONS:
            raise ServiceError(f"at most {MAX_CONNECTIONS} services can be connected")
        return others

    def _idle(self) -> None:
        from ghost.agent.store import TaskStore

        try:
            store = TaskStore(self.data_dir)
            busy = any(store.is_running(row.task_id) for row in store.all())
        except (sqlite3.Error, OSError):
            raise ServiceError(
                "cannot tell whether a task is running: nothing was changed"
            ) from None
        if busy:
            raise ServiceError("a task is running: change connections when it has ended")

    def _change(
        self,
        audit: AuditLog,
        caller: str,
        action: str,
        details: dict[str, Any],
        connections: list[Connection],
    ) -> None:
        """One audit row per change, written before it; never the token."""
        try:
            row = audit.record(
                caller=caller,
                tool=f"connections.{action}",
                args_json=json.dumps(details),
                approved=1,
                status="started",
            )
        except sqlite3.Error:
            raise ServiceError("the audit log is unavailable, so nothing was changed") from None
        temp = self.data_dir / f"{FILE}.{secrets.token_hex(4)}.tmp"
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(temp, "x", encoding="utf-8") as f:
                f.write(_File(connections=connections).model_dump_json())
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.data_dir / FILE)
        except OSError as e:
            audit.update(row, status="error", error=type(e).__name__)
            raise ServiceError(f"could not save the connections ({type(e).__name__})") from None
        finally:
            temp.unlink(missing_ok=True)
        audit.update(row, status="ok")

    def connect(self, target: str, token: str, audit: AuditLog, *, caller: str) -> Connection:
        """Connect (or connect again) `target`, a service of the list or an address. Tried at
        once: if the list of tools cannot be fetched, nothing is saved."""
        token = token.strip()
        if token_shaped(token):
            add_secret(token)
        self._idle()
        if known := CATALOGUE.get(target):
            service, url = known.id, known.url
            if known.token and not token:
                raise ServiceError(f"{known.name} needs a token")
            if not known.token:
                token = ""
        else:
            url, service = own_url(target)
        if token and not token_shaped(token):
            raise ServiceError("that does not look like a token (16 to 4096 characters, no spaces)")
        try:
            self._protect(b"ghost")  # before anything is sent: could it be saved at all?
        except (NotImplementedError, OSError):
            raise ServiceError(
                "connecting needs Windows (its data protection); Linux comes with Phase 1c"
            ) from None
        self._others(service)  # before anything is sent
        try:
            session = Session(url, token or None, self.net)
            listed = session.list_tools()
        except ToolError as e:
            raise ServiceError(f"not connected: {e}") from None
        sealed = None
        if token:
            blob = self._protect(json.dumps({"url": url, "token": token}).encode())
            sealed = base64.b64encode(blob).decode("ascii")
        ticked = known.default_tools if known else frozenset()
        connection = Connection(
            service=service,
            id=secrets.token_hex(4),
            url=url,
            token=sealed,
            tools=[_saved(t, t.name in ticked and not t.destructive) for t in listed],
            left_out=session.left_out,
        )
        details = {"service": service, "host": connection.host}
        # the list can take a while: look and read again, so that nothing changed meanwhile is
        # undone (a removed connection would come back with its token, A213)
        with self._locked():
            self._idle()
            self._change(audit, caller, "add", details, [*self._others(service), connection])
        return connection

    def tick(
        self, service: str, name: str, version: str, on: bool, audit: AuditLog, *, caller: str
    ) -> None:
        """Tick or untick one tool. `version` is the one the owner was shown."""
        self._idle()
        with self._locked():
            connections = self._listed_for_change()
            for connection in connections:
                if connection.service == service and (tool := connection.tool(name)):
                    if tool.fingerprint != version:
                        raise ServiceError("that tool changed meanwhile: look at it again")
                    if on and tool.unusable:
                        raise ServiceError(
                            "Ghost cannot use that tool now: connect the service again"
                        )
                    tool.ticked, tool.changed = on, False
                    details = {"service": service, "tool": name, "on": on}
                    self._change(audit, caller, "tick", details, connections)
                    return
        raise ServiceError("no such tool")

    def disconnect(self, service: str, audit: AuditLog, *, caller: str) -> Connection:
        """Forget the connection and its token."""
        self._idle()
        with self._locked():
            connections = self._listed_for_change()
            gone = next((c for c in connections if c.service == service), None)
            if gone is None:
                raise ServiceError("that service is not connected")
            keep = [c for c in connections if c is not gone]
            self._change(audit, caller, "remove", {"service": service}, keep)
        return gone

    def switch_off(self, service: str, name: str, now: Listed | None, audit: AuditLog) -> None:
        """The service changed (or removed) a tool: keep what it says now, unticked."""
        with self._locked():
            connections = self._listed_for_change()
            for connection in connections:
                if connection.service == service and (old := connection.tool(name)):
                    i = connection.tools.index(old)
                    if now:
                        new = _saved(now, False).model_copy(update={"changed": True})
                    else:
                        off = {"ticked": False, "changed": False, "unusable": True}
                        new = old.model_copy(update=off)
                    connection.tools[i] = new
                    details = {"service": service, "tool": name}
                    self._change(audit, "ghost", "tool_changed", details, connections)


def _saved(tool: Listed, ticked: bool) -> SavedTool:
    return SavedTool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.input_schema,
        reads=tool.reads,
        destructive=tool.destructive,
        fingerprint=tool.fingerprint,
        ticked=ticked,
        cut=tool.cut,
    )
