"""The messages on the UI's one WebSocket (plan section 4), checked with Pydantic.

What the page sends is untrusted until it is parsed here: an unknown type or any invalid field is
an error, and the server closes the connection. What the server sends is built from these models
too, so the page can rely on its shape.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ghost import __version__
from ghost.config import Settings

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


FromPage = Annotated[Hello | Start | Answer | Stop, Field(discriminator="type")]
_FROM_PAGE = TypeAdapter(FromPage)


def parse_from_page(raw: str) -> Hello | Start | Answer | Stop:
    """Raises `pydantic.ValidationError` for anything that is not exactly one of the messages."""
    return _FROM_PAGE.validate_json(raw, strict=True)


# --- to the page ---------------------------------------------------------------------------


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


def summarize(settings: Settings) -> Summary:
    return Summary(
        version=__version__,
        agent_model=settings.agent_model,
        vision_model=settings.vision_model,
        llm_host=settings.llm_base_url.host or "?",
        allowed_roots=[str(p) for p in settings.allowed_roots],
        desktop_apps=list(settings.desktop_apps),
        browser=settings.browser,
        vision=settings.vision,
    )


class StatusMsg(BaseModel):
    type: Literal["status"] = "status"
    running: bool
    settings: Summary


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
    operations: int
    ops_hash: str
    seconds_left: int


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
    actions: list[ActionLine]


class NoticeMsg(BaseModel):
    type: Literal["notice"] = "notice"
    text: str
