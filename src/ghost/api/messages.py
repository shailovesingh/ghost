"""The messages on the UI's one WebSocket (plan section 4), checked with Pydantic.

What the page sends is untrusted until it is parsed here: an unknown type or any invalid field is
an error, and the server closes the connection. What the server sends is built from these models
too, so the page can rely on its shape.
"""

from __future__ import annotations

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ghost import __version__, folders, schedules
from ghost.config import Settings
from ghost.platform import KNOWN_FOLDER_NAMES, known_folder
from ghost.security.approval import printable
from ghost.services.catalogue import CATALOGUE
from ghost.services.store import read as read_connections

MAX_TASK_CHARS = 2000
MAX_FRAME_CHARS = 16_384  # nothing the page sends is longer than a task plus its envelope


# --- from the page -------------------------------------------------------------------------


class _FromPage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Hello(_FromPage):
    type: Literal["hello"]
    token: str = Field(max_length=256)


class Start(_FromPage):
    type: Literal["start"]
    task: str = Field(min_length=1, max_length=MAX_TASK_CHARS)
    # A reply to the task before (D68). The page sends only this flag, never earlier content:
    # the server has its own record. False starts a new chat.
    follow_up: bool = False

    @field_validator("task")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("the task is empty")
        return v


class Answer(_FromPage):
    type: Literal["answer"]
    id: str = Field(max_length=64)  # the open request this answer is for
    ops_hash: str = Field(max_length=128)  # the hash of what the owner was shown
    approve: bool


class Stop(_FromPage):
    type: Literal["stop"]


class Undo(_FromPage):
    """Take back what a task changed. Only asks: the list comes as an approval request."""

    type: Literal["undo"]
    task_id: str = Field(pattern=r"^[0-9a-f]{8,32}$")


class Resume(_FromPage):
    """Continue a saved task. Only its id: the page never sends task content."""

    type: Literal["resume"]
    task_id: str = Field(pattern=r"^[0-9a-f]{8}$")


class DeleteTask(_FromPage):
    """What `ghost forget` does, confirmed on the page."""

    type: Literal["delete_task"]
    task_id: str = Field(pattern=r"^[0-9a-f]{8}$")


class ScheduleAdd(_FromPage):
    """The owner makes a schedule (D85). No tool and no box can."""

    type: Literal["schedule_add"]
    task: str = Field(min_length=1, max_length=MAX_TASK_CHARS)
    kind: schedules.Kind
    time: str = Field(pattern=schedules.TIME)
    date: str = Field(default="", pattern=r"^(\d{4}-\d\d-\d\d)?$")  # `once`
    weekday: int = Field(default=0, ge=0, le=6)  # `weekly`: 0 is Monday

    @field_validator("task")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("the task is empty")
        return v


class ScheduleSet(_FromPage):
    type: Literal["schedule_set"]
    id: str = Field(pattern=r"^[0-9a-f]{8}$")
    on: bool


class ScheduleDelete(_FromPage):
    type: Literal["schedule_delete"]
    id: str = Field(pattern=r"^[0-9a-f]{8}$")


class ScheduleRun(_FromPage):
    type: Literal["schedule_run"]
    id: str = Field(pattern=r"^[0-9a-f]{8}$")


class FolderAdd(_FromPage):
    """The owner's wish to add a folder. Nothing changes until it is confirmed."""

    type: Literal["folder_add"]
    path: str = Field(min_length=1, max_length=1024)  # or downloads / documents / desktop


class FolderConfirm(_FromPage):
    type: Literal["folder_confirm"]
    id: str = Field(max_length=64)  # of the `folder_pending` that showed the resolved folder


class FolderRemove(_FromPage):
    type: Literal["folder_remove"]
    path: str = Field(min_length=1, max_length=1024)


class ConnectionAdd(_FromPage):
    """Connect a service of Ghost's list, or (an address) ask to connect the owner's own server,
    which is only shown back to be confirmed."""

    type: Literal["connection_add"]
    target: str = Field(min_length=1, max_length=500)
    token: str = Field(default="", max_length=4096)


class ConnectionConfirm(_FromPage):
    type: Literal["connection_confirm"]
    id: str = Field(max_length=64)  # of the `connection_pending` that showed the host
    token: str = Field(default="", max_length=4096)


class ConnectionTick(_FromPage):
    type: Literal["connection_tick"]
    service: str = Field(max_length=100)
    tool: str = Field(max_length=128)
    version: str = Field(max_length=64)  # of the tool as it was shown
    on: bool


class ConnectionRemove(_FromPage):
    type: Literal["connection_remove"]
    service: str = Field(max_length=100)


class SigninAsk(_FromPage):
    """Ask to sign in to a service of Ghost's list: only shown back, with both hosts. The page
    names a service, never an address."""

    type: Literal["connection_signin"]
    service: str = Field(max_length=100)


class SigninConfirm(_FromPage):
    type: Literal["connection_signin_confirm"]
    id: str = Field(max_length=64)  # of the `signin_pending` that showed the hosts


class SigninCancel(_FromPage):
    type: Literal["connection_signin_cancel"]


ConnectionMessage = (
    ConnectionAdd
    | ConnectionConfirm
    | ConnectionTick
    | ConnectionRemove
    | SigninAsk
    | SigninConfirm
    | SigninCancel
)
ScheduleMessage = ScheduleAdd | ScheduleSet | ScheduleDelete | ScheduleRun
Message = (
    Hello
    | Start
    | Answer
    | Stop
    | Undo
    | Resume
    | DeleteTask
    | ScheduleMessage
    | FolderAdd
    | FolderConfirm
    | FolderRemove
    | ConnectionMessage
)
FromPage = Annotated[Message, Field(discriminator="type")]
_FROM_PAGE = TypeAdapter(FromPage)


def parse_from_page(raw: str) -> Message:
    """Raises `pydantic.ValidationError` for anything that is not exactly one of the messages."""
    return _FROM_PAGE.validate_json(raw, strict=True)


# --- to the page ---------------------------------------------------------------------------


class FolderInfo(BaseModel):
    path: str
    source: Literal["env", "added"]


class ToolInfo(BaseModel):
    """A tool as its service describes it: untrusted text, shown as text."""

    name: str
    description: str
    claim: str
    version: str
    ticked: bool
    changed: bool
    cut: bool = False  # the service sent more of the description
    unusable: bool = False
    arguments: list[str] = Field(default_factory=list)  # "*": required


class ServiceInfo(BaseModel):
    """One card of the Connections page. Never a token."""

    id: str
    name: str
    host: str
    about: str
    how: str
    needs_token: bool
    connected: bool
    has_token: bool
    tools: list[ToolInfo] = Field(default_factory=list)
    left_out: int = 0  # tools Ghost cannot use
    sign_in_host: str = ""  # empty: this service has no sign-in
    signed_in: bool = False
    expired: bool = False  # sign in again


def _services(settings: Settings) -> list[ServiceInfo]:
    """The catalogue, each with its connection if there is one, then the owner's own servers."""
    connections = {c.service: c for c in read_connections(settings.data_dir)[0]}

    def info(service: str, name: str, host: str, about: str, how: str, needs: bool) -> ServiceInfo:
        c = connections.get(service)
        tools = [
            ToolInfo(
                name=t.name,
                description=printable(t.description),  # all of it: what the model gets
                cut=t.cut,
                unusable=t.unusable,
                arguments=[
                    printable(f"{n}*" if n in t.input_schema.get("required", []) else n)
                    for n in t.input_schema.get("properties") or {}
                ],
                claim=t.claim,
                version=t.fingerprint,
                ticked=t.ticked,
                changed=t.changed,
            )
            for t in (c.tools if c else [])
        ]
        return ServiceInfo(
            id=service,
            name=name,
            host=host,
            about=about,
            how=how,
            needs_token=needs,
            connected=c is not None,
            has_token=c is not None and c.token is not None and not c.signed_in,
            sign_in_host=urlsplit(known.signin.issuer).netloc
            if (known := CATALOGUE.get(service)) and known.signin
            else "",
            signed_in=c is not None and c.signed_in,
            expired=c is not None and c.expired,
            tools=tools,
            left_out=c.left_out if c else 0,
        )

    listed = [
        info(s.id, s.name, urlsplit(s.url).hostname or "", s.about, s.how, s.token)
        for s in CATALOGUE.values()
    ]
    own = [
        info(c.service, c.service, c.host, "Your own server.", "", False)
        for c in connections.values()
        if c.service not in CATALOGUE
    ]
    return listed + own


class Summary(BaseModel):
    """Like `ghost info`: settings the page may show. Never the key."""

    version: str
    agent_model: str
    vision_model: str
    llm_host: str
    allowed_roots: list[str]
    desktop_apps: list[str]
    browser: bool
    vision: bool
    web_search: Literal["off", "Tavily"]  # which service, never the key
    folders: list[FolderInfo] = Field(default_factory=list)
    folder_notes: list[str] = Field(default_factory=list)
    quick_folders: list[str] = Field(default_factory=list)  # buttons the page offers
    services: list[ServiceInfo] = Field(default_factory=list)


def _quick_folders() -> list[str]:
    try:
        known_folder(KNOWN_FOLDER_NAMES[0])
    except (NotImplementedError, OSError):
        return []
    return list(KNOWN_FOLDER_NAMES)


def summarize(settings: Settings) -> Summary:
    roots, notes = folders.effective(settings)
    return Summary(
        version=__version__,
        agent_model=settings.agent_model,
        vision_model=settings.vision_model,
        llm_host=settings.llm_base_url.host or "?",
        allowed_roots=[str(p) for p, _ in roots],
        folders=[FolderInfo(path=str(p), source=source) for p, source in roots],
        folder_notes=notes,
        quick_folders=_quick_folders(),
        desktop_apps=list(settings.desktop_apps),
        browser=settings.browser,
        vision=settings.vision,
        web_search="Tavily" if settings.search_ready else "off",
        services=_services(settings),
    )


class StatusMsg(BaseModel):
    type: Literal["status"] = "status"
    running: bool
    connecting: bool = False  # a service's tools are being fetched
    signing_in: str = ""  # the name of the service whose sign-in page is open
    settings: Summary


class SigninPendingMsg(BaseModel):
    type: Literal["signin_pending"] = "signin_pending"
    id: str
    name: str
    host: str  # where Ghost sends its requests
    sign_in_host: str  # where the owner signs in


class StepMsg(BaseModel):
    type: Literal["step"] = "step"
    line: str  # already through `printable()`


class ApprovalMsg(BaseModel):
    type: Literal["approval"] = "approval"
    id: str
    tool: str
    risk: str
    source: str
    lines: list[str]  # through `printable()`
    reminder: list[str]  # of a long one: its first lines again, shown by the buttons (A180)
    operations: int
    ops_hash: str
    seconds_left: int
    total_seconds: int  # how long this question had when it was asked (for the page's bar)


class FolderPendingMsg(BaseModel):
    """What `folder_add` would add: the resolved folder, to be confirmed once with `id`."""

    type: Literal["folder_pending"] = "folder_pending"
    id: str
    path: str


class ConnectionPendingMsg(BaseModel):
    """The owner's own server as it would be connected: confirmed once with `id`."""

    type: Literal["connection_pending"] = "connection_pending"
    id: str
    host: str
    url: str


class ApprovalClosedMsg(BaseModel):
    type: Literal["approval_closed"] = "approval_closed"
    id: str
    reason: Literal["approved", "denied", "timed out", "cancelled"]


class ActionLine(BaseModel):
    n: int
    tool: str
    args: str
    status: str


class ResultMsg(BaseModel):
    type: Literal["result"] = "result"
    report: str  # the same text `ghost do` prints
    outcome: str
    exit_code: int
    reason: str
    resumable: bool
    task_id: str | None
    private: bool  # this chat has read files or windows: a reply cannot search or browse
    actions: list[ActionLine]
    changed: bool = False  # Ghost holds undo records for this task


class UndoneMsg(BaseModel):
    """How an undo ended. The lines are Ghost's own, through `printable()`."""

    type: Literal["undone"] = "undone"
    task_id: str
    ok: bool
    lines: list[str]
    changed: bool  # something of this task can still be taken back


class WaitingTask(BaseModel):
    """A saved task that can be continued, also one of `ghost do`. Text through `printable()`."""

    id: str
    task: str
    updated: str  # ISO, UTC
    reason: str


class RunInfo(BaseModel):
    at: str
    status: str
    report: str
    waiting: bool  # it can still be resumed


class ScheduleInfo(BaseModel):
    id: str
    task: str
    when: str
    on: bool
    next: str  # "": none
    note: str
    run: RunInfo | None = None


class ListsMsg(BaseModel):
    """What waits for the owner and what is scheduled: sent whole whenever it changes."""

    type: Literal["lists"] = "lists"
    waiting: list[WaitingTask]
    schedules: list[ScheduleInfo]
    problem: str = ""  # why no schedule runs here


class StartedMsg(BaseModel):
    """A run the page did not type: it says what is running and where it belongs."""

    type: Literal["started"] = "started"
    task_id: str  # "" for a scheduled run
    text: str
    kind: Literal["resumed", "scheduled", "run_now"]
    in_chat: bool  # it continues a turn of the chat the server holds


class NoticeMsg(BaseModel):
    type: Literal["notice"] = "notice"
    text: str
