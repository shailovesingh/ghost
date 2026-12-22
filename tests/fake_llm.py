"""A scripted stand-in for the model: no network, no key."""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

from ghost.llm import LLMError, Reply, ToolCall, Usage, VisionReply

_ids = itertools.count(1)


def call(name: str, args: dict[str, Any] | str, id: str | None = None) -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args)
    return ToolCall(id=id or f"call_{next(_ids)}", name=name, arguments=raw)


def reply(*calls: ToolCall, text: str = "", tokens: int = 100) -> Reply:
    return Reply(
        text=text,
        tool_calls=list(calls),
        usage=Usage(prompt_tokens=tokens, completion_tokens=0, total_tokens=tokens),
        finish_reason="tool_calls" if calls else "stop",
    )


def finish(outcome: str = "done", summary: str = "ok", evidence: list[int] | None = None, **kw):
    args = {"outcome": outcome, "summary": summary, "evidence": evidence or []}
    return call("finish", args, **kw)


def assert_every_call_answered_once(messages: list[dict[str, Any]]) -> None:
    """The provider rejects a conversation where a tool call has no answer (or two)."""
    pending: list[str] = []
    for m in messages:
        if m["role"] == "assistant":
            assert not pending, f"unanswered tool calls before the next turn: {pending}"
            pending = [c["id"] for c in m.get("tool_calls", [])]
        elif m["role"] == "tool":
            assert m["tool_call_id"] in pending, f"answer without a call, or twice: {m}"
            pending.remove(m["tool_call_id"])
        elif m["role"] == "user" and pending:
            raise AssertionError(f"user message while calls are unanswered: {pending}")
    assert not pending, f"unanswered tool calls at the end: {pending}"


class FakeLLM:
    """Returns the scripted replies in order (an exception in the list is raised). It keeps a
    deep copy of every conversation it was sent and checks the answer rule on each."""

    def __init__(self, *script: Reply | Exception, on_chat=None) -> None:
        self.script = list(script)
        self.seen: list[list[dict[str, Any]]] = []
        self.tools_seen: list[list[dict[str, Any]]] = []
        self.on_chat = on_chat

    def chat(self, messages, tools) -> Reply:
        snapshot = copy.deepcopy(list(messages))
        self.seen.append(snapshot)
        self.tools_seen.append(copy.deepcopy(list(tools)))
        assert_every_call_answered_once(snapshot)
        if self.on_chat:
            self.on_chat(len(self.seen))
        assert self.script, "the model was called more often than the test scripted"
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def api_error(kind: str = "rate_limit", text: str = "HTTP 429: slow down") -> LLMError:
    return LLMError(kind, text)


class FakeVision:
    """A stand-in for `LLM.describe`: answers from a script of texts (an exception is raised) and
    keeps every `(png, question, system)` it was sent. No network, no key."""

    def __init__(self, *script: str | Exception) -> None:
        self.script = list(script)
        self.calls: list[tuple[bytes, str, str]] = []

    def __call__(self, png: bytes, question: str, system: str) -> VisionReply:
        self.calls.append((png, question, system))
        assert self.script, "the vision model was called more often than the test scripted"
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return VisionReply(text=item, usage=Usage(prompt_tokens=900, total_tokens=905), seconds=0.1)
