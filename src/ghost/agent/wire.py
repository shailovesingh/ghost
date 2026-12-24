"""What the agent loop and the executor say to each other (Phase 8b, D57-D58).

The loop (`graph.py`) asks a `Host` for everything that is not "think about the conversation": the
facts for the prompt, the model request, preparing, asking and committing a tool call, what the
audit log says, a line for the owner, the end. `LocalHost` (`host.py`) answers in the same process,
as before. In the box the loop talks to a `PipeHost` (`box.py`), which sends the same questions as
JSON lines over a pipe to a `BoxHost` (`host.py`) in the process the owner started.

This module is the shared vocabulary and imports nothing heavy: no executor, no LangGraph. Every
message is a Pydantic model that forbids unknown fields. Whatever the box sends is untrusted; the
models only shape it, and the host decides (see `BoxHost`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ghost.agent.errors import CannotResume, HostError, TaskBusy  # noqa: F401  (re-exported)
from ghost.agent.record import TaskResult
from ghost.llm import Reply
from ghost.memory import Preference
from ghost.tools.base import Observation

# One line on the pipe, in bytes. A model reply, a tool result or a conversation is far below it;
# anything longer is a broken or hostile peer, and ends the box.
MAX_LINE = 4 * 1024 * 1024
MAX_N = 100_000  # the largest call number a request may name
BOX_TOKEN_CHARS = 64


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# --- host -> box: the first line, and the answers -------------------------------------------------


class LimitsMsg(Wire):
    model_calls: int
    failed_in_a_row: int
    same_call: int
    user_denials: int
    seconds: float
    tokens: int
    input_tokens: int


class Hello(Wire):
    """The host's first line. It names the one task this box is for; the box has no other source
    of facts (no settings, no key, no environment)."""

    task_id: str
    mode: Literal["new", "resume"]
    task: str = ""
    llm_url: str
    llm_model: str
    limits: LimitsMsg
    last_call_number: int = 0  # the newest call of this task the audit log knows (a resume checks)
    title: str = ""  # a resumed task's title, from the host's own list
    earlier: str = Field(default="", max_length=4000)  # a follow-up's record of earlier tasks
    tasks_dir: str  # this task's folder: the only folder the box may write


class Facts(Wire):
    """What the prompt and the loop's own rules need from the executor's side."""

    roots: list[str]
    desktop_apps: list[str]
    browser: bool
    vision_tools: bool
    memory_tools: bool
    web_search: bool
    services: list[str] = Field(default_factory=list)  # connected, for the prompt's one line
    preferences: list[Preference]
    tools: list[dict[str, Any]]  # the schemas the model is offered
    by_model: dict[str, str]  # the name the model sees -> the registry's name
    risks: dict[str, int]  # every registered tool's risk tier, for the loop's read counters
    notes: list[str] = Field(default_factory=list)  # lines for the owner, said when the loop starts
    vision_calls: int = 0
    vision_tokens: int = 0
    private_read: bool = (
        False  # the D29 mark as it stands (a resume rebuilds it from the audit log)
    )


class Counters(Wire):
    """What the host holds that the saved state mirrors (the host's numbers, not the box's)."""

    private_read: bool
    vision_calls: int
    vision_tokens: int


class PrepareResult(Wire):
    final: Observation | None = None  # denied or invalid: already audited, nothing is held
    token: str | None = None  # the call is held in the host's memory under this name
    asks: bool = False  # the owner must answer before it can run
    counters: Counters


class CommitResult(Wire):
    obs: Observation
    operations: int | None = None
    ran: bool = False
    counters: Counters


class AuditRow(Wire):
    """The columns of one audit row that the loop reads when it asks what happened."""

    id: int
    tool: str
    args_json: str | None = None
    decision: str | None = None
    risk: int | None = None
    approved: int | None = None
    status: str
    verified: int | None = None
    error: str | None = None


class ErrorInfo(Wire):
    kind: str
    message: str


class Answer(Wire):
    id: int
    ok: bool
    result: dict[str, Any] | None = None
    error: ErrorInfo | None = None


class CancelMsg(Wire):
    cancel: Literal[True]


# --- box -> host: the requests --------------------------------------------------------------------


class Begin(Wire):
    op: Literal["begin"]
    id: int
    resumed: bool
    private_read: bool  # what the saved state says (a hint: it can only make the host stricter)


class ToolFunction(Wire):
    name: str = Field(max_length=200)
    arguments: str


class ToolCall(Wire):
    id: str
    type: Literal["function"]
    function: ToolFunction


class Message(Wire):
    """One message of the conversation, as the loop builds it and no other shape: text only. The
    host relays what the box sends to the provider, so it must not carry more than the loop could
    make (for example an image part that makes the provider fetch an address)."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class Chat(Wire):
    op: Literal["chat"]
    id: int
    messages: list[Message]
    tools: list[dict[str, Any]] = Field(default_factory=list)  # ignored: the host uses its own


class Prepare(Wire):
    op: Literal["prepare"]
    id: int
    name: str = Field(max_length=200)
    raw: str = Field(max_length=MAX_LINE // 4)
    n: int = Field(ge=1, le=MAX_N)


class Ask(Wire):
    op: Literal["ask"]
    id: int
    token: str = Field(max_length=BOX_TOKEN_CHARS)


class Commit(Wire):
    op: Literal["commit"]
    id: int
    token: str = Field(max_length=BOX_TOKEN_CHARS)


class AuditCall(Wire):
    op: Literal["audit_call"]
    id: int
    n: int = Field(ge=1, le=MAX_N)


class Say(Wire):
    op: Literal["say"]
    id: int
    line: str = Field(max_length=20_000)


class Skipped(Wire):
    """The loop did not run call `n` (the owner said no to the one before, or the task is ending):
    an entry for the report. It is the box's word and changes nothing: a call that has an audit row
    is reported from the row. The host takes only the loop's own reasons and a short, escaped
    copy of the arguments (the text of an entry is never a free field of the box's)."""

    op: Literal["skipped"]
    id: int
    n: int = Field(ge=1, le=MAX_N)
    tool: str = Field(max_length=200)
    args: str = Field(max_length=1000)
    why: Literal["the task is finished", "the task is stopping", "you denied the previous action"]


class Claim(Wire):
    """How the loop says the task ended. The words are the model's (the summary) or the loop's (the
    reason). The host takes no counts, no actions and no risk from it."""

    status: Literal["done", "failed", "needs_user", "unfinished", "stopped", "cancelled"]
    summary: str = Field(default="", max_length=4000)
    reason: str = Field(default="", max_length=1000)
    answer_only: bool = False
    evidence: list[Annotated[int, Field(ge=0, lt=2**63)]] = Field(
        default_factory=list, max_length=50
    )
    resumable: bool = False


class Finish(Wire):
    op: Literal["finish"]
    id: int
    claim: Claim


class Cannot(Wire):
    """A resume that cannot be done (`CannotResume` in the box): the reason for the owner."""

    op: Literal["cannot"]
    id: int
    reason: str = Field(max_length=1000)
    delete: bool = False  # nothing is left to continue: the host deletes the task's files


Request = Annotated[
    Begin | Chat | Prepare | Ask | Commit | AuditCall | Say | Skipped | Finish | Cannot,
    Field(discriminator="op"),
]


# --- the loop's view of everything outside it -----------------------------------------------------


class Host(Protocol):
    """What `graph.py` needs. Every method may raise `HostError` in the box (a refused or failed
    request); the loop treats that like any other unexpected failure and ends the task."""

    @property
    def cancelled(self) -> bool: ...

    @property
    def private_read(self) -> bool: ...

    @property
    def vision(self) -> tuple[int, int]: ...

    def last_call_number(self) -> int: ...

    def begin(self, *, resumed: bool, private_read: bool) -> Facts: ...

    def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> Reply: ...

    def prepare(self, name: str, raw: str, n: int) -> PrepareResult: ...

    def holds(self, token: object) -> bool: ...

    def needs_answer(self, token: object) -> bool: ...

    def ask(self, token: str) -> None: ...

    def commit(self, token: str) -> CommitResult | None: ...

    def audit_call(self, n: int) -> dict[str, Any] | None: ...

    def skipped(
        self, n: int, tool: str, args: str, why: str
    ) -> None: ...  # `why`: one of the loop's three phrases

    def say(self, line: str) -> None: ...

    def end_task(self) -> None: ...

    def finish(self, result: TaskResult, *, task: str, resumed: bool) -> TaskResult: ...
