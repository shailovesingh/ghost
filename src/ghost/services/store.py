"""The owner's connections: `data/connections.json` and the tokens in it (9c).

Only the owner connects, ticks and disconnects (the console or the page), never a tool, and not
while a task runs. The one change a task makes is to switch a tool off that the service changed.
The token is encrypted with DPAPI together with the address it was saved for, so an edited
address in the file does not get it. After a sign-in (Part B) the refresh token and the program's
own secret are sealed with it, and a token is renewed by one Ghost at a time, under the lock.
 A damaged file connects to nothing and is never written over.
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
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from ghost import platform
from ghost.log import add_secret
from ghost.services import signin
from ghost.services.catalogue import CATALOGUE
from ghost.services.client import TIMEOUT_S, Listed, Net, Session, token_shaped
from ghost.storage import AuditLog
from ghost.tools.base import ToolError

FILE = "connections.json"
MAX_CONNECTIONS = 20
RENEW_BEFORE_S = 60  # a token that ends within this is renewed before the call
SIGN_IN_AGAIN = "the sign-in for this service has ended: the owner must sign in again"
_HOST = re.compile(
    r"(?=.{4,100}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"
)
_PATH = re.compile(r"(?:/[A-Za-z0-9._~%!$&'()*+,;=:@-]*){0,20}")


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
    signed_in: bool = False  # by signing in: `token` then holds a whole `signin.Grant`
    # the sign-in has ended, or a renewal was sent and its answer never saved
    expired: bool = False
    _note: str = PrivateAttr("")  # for the owner, about this connecting; never saved

    @property
    def note(self) -> str:
        return self._note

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
    names it. A sign-in only where the list has one. Anything else in the file is not used."""
    known = CATALOGUE.get(connection.service)
    if connection.signed_in and not (known and known.signin):
        return None
    if known:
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
        open_browser: Callable[[str], bool] = webbrowser.open,
    ) -> None:
        self.data_dir = data_dir
        self.net = net or Net()
        self._protect = protect or platform.protect_data
        self._unprotect = unprotect or platform.unprotect_data
        self._open_browser = open_browser

    # -- reading ----------------------------------------------------------------------------

    def all(self) -> list[Connection]:
        return read(self.data_dir)[0]

    def get(self, service: str) -> Connection | None:
        return next((c for c in self.all() if c.service == service), None)

    def _unsealed(self, connection: Connection) -> dict[str, Any]:
        """What was sealed, only for the address it was saved for. Every secret in it is known
        to `redact` from now on."""
        assert connection.token is not None
        try:
            saved = json.loads(self._unprotect(base64.b64decode(connection.token, validate=True)))
            url, token = saved.pop("url"), saved["token"]
            if url != connection.url or not token_shaped(token):
                raise ValueError("saved for another address")
            hidden = [token]
            if connection.signed_in:
                hidden = signin.Grant.model_validate(saved).secrets()
        except (ValueError, TypeError, KeyError, AttributeError, OSError, NotImplementedError):
            raise ToolError(
                "the saved token cannot be read: disconnect the service and connect it again"
            ) from None
        for value in hidden:
            if token_shaped(value):
                add_secret(value)
        return saved

    def token(self, connection: Connection) -> str | None:
        """The token that goes to the service."""
        return None if connection.token is None else self._unsealed(connection)["token"]

    def _grant(self, connection: Connection) -> signin.Grant:
        if connection.token is None:
            raise ToolError(SIGN_IN_AGAIN)
        return signin.Grant.model_validate(self._unsealed(connection))

    def _seal(self, url: str, content: dict[str, Any]) -> str:
        blob = self._protect(json.dumps({"url": url, **content}).encode())
        return base64.b64encode(blob).decode("ascii")

    def register_secrets(self) -> None:
        """Every saved token is masked from the start of a task, not only once it is used."""
        for connection in self.all():
            with contextlib.suppress(ToolError):  # unreadable: it cannot be sent either
                self.token(connection)

    def session(
        self, connection: Connection, check: Callable[[], None], audit: AuditLog
    ) -> Session:
        """A session for one call. A sign-in that is about to end is renewed first."""
        if connection.signed_in:
            grant = self._grant(connection)
            due = grant.expires is not None and grant.expires - RENEW_BEFORE_S <= time.time()
            if due or connection.expired:  # `expired` may be another Ghost renewing right now
                connection = self.renew(connection.service, grant.token, audit, check)
        return Session(connection.url, self.token(connection), self.net, check)

    def renew(
        self, service: str, stale: str, audit: AuditLog, check: Callable[[], None]
    ) -> Connection:
        """New tokens in place of `stale`, once. One Ghost at a time: under the lock the file is
        read again, so a token another Ghost renewed is used, not renewed again. The refresh
        token works once, so the connection is marked before it is sent: if the answer is lost,
        or Ghost ends meanwhile, the owner signs in again and nothing is sent twice."""
        try:
            with self._locked(TIMEOUT_S + 10, check):
                connections = self._listed_for_change()
                found = next((c for c in connections if c.service == service and c.signed_in), None)
                if found is None:
                    raise ToolError("the connection changed meanwhile")
                grant = self._grant(found)
                if grant.token != stale:
                    return found
                if found.expired:
                    raise ToolError(SIGN_IN_AGAIN)
                details = {"service": service}
                if grant.refresh is None:  # nothing to renew with: say so on the page too
                    found.expired = True
                    self._change(audit, "ghost", "sign_in_ended", details, connections)
                    raise ToolError(SIGN_IN_AGAIN)
                found.expired = True
                self._change(audit, "ghost", "renew", details, connections)
                sent: list[bool] = []
                try:
                    new = signin.renew(
                        CATALOGUE[service], grant, self.net, check, lambda: sent.append(True)
                    )
                except BaseException as e:
                    if not sent:  # nothing left this computer: the token is still good
                        found.expired = False
                        self._change(audit, "ghost", "renew_not_sent", details, connections)
                    elif isinstance(e, ToolError):
                        raise ToolError(f"{e}. {SIGN_IN_AGAIN}") from None
                    raise
                found.token = self._seal(found.url, new.model_dump())
                found.expired = False
                self._change(audit, "ghost", "renewed", details, connections)
                return found
        except ServiceError as e:
            raise ToolError(str(e)) from None

    def ended(self, service: str, token: str, audit: AuditLog) -> None:
        """The service refused a token just renewed: the sign-in has ended. Marked, so that
        nothing renews again and the page offers to sign in (A236)."""
        with contextlib.suppress(ServiceError, ToolError), self._locked():
            connections = self._listed_for_change()
            for c in connections:
                if c.service == service and c.signed_in and self._grant(c).token == token:
                    c.expired = True
                    self._change(audit, "ghost", "sign_in_ended", {"service": service}, connections)

    # -- the owner's changes ----------------------------------------------------------------

    def _listed_for_change(self) -> list[Connection]:
        connections, warning = read(self.data_dir)
        if warning:
            raise ServiceError(f"{warning}. Nothing was changed: repair or delete that file first")
        return connections

    @contextlib.contextmanager
    def _locked(self, wait_s: float = 2.0, check: Callable[[], None] = lambda: None):
        """Held from reading the file to writing it: the page and the console are two processes."""
        until = time.monotonic() + wait_s
        while True:
            if handle := platform.try_lock_file(self.data_dir / f"{FILE}.lock"):
                with handle:
                    yield
                return
            if time.monotonic() > until:
                raise ServiceError("the connections are being changed elsewhere: try again")
            check()
            time.sleep(0.05)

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
            _replace(temp, self.data_dir / FILE)
        except OSError as e:
            audit.update(row, status="error", error=type(e).__name__)
            raise ServiceError(f"could not save the connections ({type(e).__name__})") from None
        finally:
            temp.unlink(missing_ok=True)
        # saved: a locked audit database must not look like a failed save, the row stays "started"
        with contextlib.suppress(sqlite3.Error):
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
            if known.signin and not known.token:
                raise ServiceError(f"{known.name} is connected by signing in")
            if known.token and not token:
                raise ServiceError(f"{known.name} needs a token")
            if not known.token:
                token = ""
        else:
            url, service = own_url(target)
        if token and not token_shaped(token):
            raise ServiceError("that does not look like a token (no spaces, 16 characters or more)")
        self._can_save(service)  # before anything is sent
        content = {"token": token} if token else None
        return self._replaced(*self._add(service, url, token or None, content, audit, caller))

    def sign_in(
        self,
        service: str,
        audit: AuditLog,
        *,
        caller: str,
        check: Callable[[], None] = lambda: None,
    ) -> Connection:
        """Connect a service of the list by signing in to it (D73). `check` raises to cancel.
        A task that starts meanwhile closes the sign-in."""
        known = CATALOGUE.get(service)
        if known is None or known.signin is None:
            raise ServiceError("there is no sign-in for that")
        self._idle()
        self._can_save(service)
        looked = time.monotonic()

        def waiting() -> None:
            nonlocal looked
            check()
            if time.monotonic() - looked >= 1:
                looked = time.monotonic()
                try:
                    self._idle()
                except ServiceError as e:  # a ToolError passes through a request unchanged
                    raise ToolError(str(e)) from None

        try:
            grant = signin.sign_in(known, self.net, self._open_browser, waiting)
        except ToolError as e:
            raise ServiceError(f"not connected: {e}") from None
        try:
            added = self._add(
                service, known.url, grant.token, grant.model_dump(), audit, caller, check, True
            )
        except BaseException:  # also Ctrl+C. `_add` raises only while nothing is saved (A239)
            signin.revoke(known, grant, self.net)  # not kept, so it should not stay allowed
            raise
        return self._replaced(*added)

    def _can_save(self, service: str) -> None:
        try:
            self._protect(b"ghost")
        except (NotImplementedError, OSError):
            raise ServiceError(
                "connecting needs Windows (its data protection); Linux comes with Phase 1c"
            ) from None
        self._others(service)

    def _add(
        self,
        service: str,
        url: str,
        token: str | None,
        content: dict[str, Any] | None,
        audit: AuditLog,
        caller: str,
        check: Callable[[], None] = lambda: None,
        signed_in: bool = False,
    ) -> tuple[Connection, Connection | None]:
        """Try and save: (the new connection, the one it replaced). Raises only if not saved."""
        try:
            session = Session(url, token, self.net, check)
            listed = session.list_tools()
        except ToolError as e:
            raise ServiceError(f"not connected: {e}") from None
        sealed = None if content is None else self._seal(url, content)
        known = CATALOGUE.get(service)
        ticked = known.default_tools if known else frozenset()
        connection = Connection(
            service=service,
            id=secrets.token_hex(4),
            url=url,
            token=sealed,
            tools=[_saved(t, t.name in ticked and not t.destructive) for t in listed],
            left_out=session.left_out,
            signed_in=signed_in,
        )
        details = {"service": service, "host": connection.host}
        # the list can take a while: look and read again, so that nothing changed meanwhile is
        # undone (a removed connection would come back with its token, A213)
        notes = []
        try:
            with self._locked():
                self._idle()
                check()
                others = self._others(service)
                before = self.get(service)
                if before and before.url == url:  # connecting again keeps the owner's choices
                    connection.tools, lost = _keep_ticks(connection.tools, before)
                    if lost:
                        notes.append(
                            "Your ticks were kept, except for tools that changed or are gone: "
                            f"{', '.join(lost)[:300]}."
                        )
                self._change(audit, caller, "add", details, [*others, connection])
        except BaseException:  # also Ctrl+C
            saved = self.get(service)
            if saved is None or saved.id != connection.id:
                raise
            # interrupted after the file was replaced: it is connected (A239)
        connection._note = " ".join(notes)
        return connection, before

    def _replaced(self, new: Connection, before: Connection | None) -> Connection:
        """Cancel the sign-in that `new`, already saved, replaced (A235). Nothing here undoes
        `new`, also not Ctrl+C (A239)."""
        if before and before.signed_in:
            try:
                done = self._cancel_at_service(before, new)
            except BaseException:
                done = False
            if not done:
                new._note = (
                    f"{new._note} {before.name} did not confirm that it cancelled the access "
                    "Ghost had before: it may still be listed there."
                ).strip()
        return new

    def _cancel_at_service(self, connection: Connection, new: Connection | None = None) -> bool:
        """Ask the service to cancel a sign-in that Ghost no longer keeps, except any token that
        `new` also has."""
        try:
            kept = self._unsealed(new) if new and new.token else {}
            return signin.revoke(
                CATALOGUE[connection.service],
                self._grant(connection),
                self.net,
                {kept.get("token"), kept.get("refresh")},
            )
        except (ToolError, KeyError, ValueError):
            return False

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

    def disconnect(
        self, service: str, audit: AuditLog, *, caller: str
    ) -> tuple[Connection, bool | None]:
        """Forget the connection and its token, then, after a sign-in, ask the service to cancel
        it. (what was removed, did the service say it cancelled: None if there was no sign-in)."""
        self._idle()
        with self._locked():
            connections = self._listed_for_change()
            gone = next((c for c in connections if c.service == service), None)
            if gone is None:
                raise ServiceError("that service is not connected")
            keep = [c for c in connections if c is not gone]
            self._change(audit, caller, "remove", {"service": service}, keep)
        if not gone.signed_in:
            return gone, None
        # deleted here first: nothing the service does can keep the token
        return gone, self._cancel_at_service(gone)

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


def _replace(new: Path, path: Path) -> None:
    """`os.replace`, patient for about 2 s: Windows refuses while another program has the file
    open, and after a renewal a failed save costs the sign-in (A237)."""
    for _ in range(40):
        try:
            os.replace(new, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(new, path)


def _keep_ticks(tools: list[SavedTool], before: Connection) -> tuple[list[SavedTool], list[str]]:
    """(the tools with the owner's ticks, what was on and is off now). A tool keeps its tick only
    if it is the one the owner saw; a new or changed one is off (A233)."""
    for tool in tools:
        old = before.tool(tool.name)
        same = old is not None and old.fingerprint == tool.fingerprint
        tool.ticked = old.ticked if same else False
        tool.changed = old.changed if same else old is not None
    on = {t.name for t in tools if t.ticked}
    return tools, sorted(t.name for t in before.tools if t.ticked and t.name not in on)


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
