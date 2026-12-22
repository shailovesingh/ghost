"""`ghost llm-check`: does the configured model call tools with *our* schemas?

Two small requests, and nothing is executed (no executor is involved, no file is touched):

1. the model is asked to call `fs__move_batch`, whose schema is nested (`$defs`), and its
   arguments must validate against the real Pydantic model;
2. the call and a made-up result are sent back, and the model must accept them and answer.

It prints the rate limits the provider reports, so the owner can see what is left.

With GHOST_VISION on, `run_vision_check` adds one request with a made-up picture (a white page with
one numbered box; no screen content): can the vision model read a Set-of-Mark number?
"""

from __future__ import annotations

import json
import sys
from typing import Protocol, TextIO

from pydantic import ValidationError

from ghost.agent.messages import assistant_message, build_tools, model_name
from ghost.llm import ChatModel, LLMError, Reply, VisionReply
from ghost.security.approval import printable
from ghost.tools.base import ToolRegistry

_TOOL = "fs.move_batch"
_ASK = (
    "This is a connection test. Call the tool once to move 'C:/scratch/a.txt' to "
    "'C:/scratch/b.txt'. Do not answer in text."
)


_VISION_NUMBER = 7
_VISION_ASK = "Which number is: the numbered box? Answer with the number only, or 0 if none."
_VISION_SYSTEM = (
    "The picture shows a numbered box. Reply with that number only, as digits, or with 0 if there "
    "is no numbered box."
)


class VisionModel(Protocol):
    def describe(self, png: bytes, question: str, system: str) -> VisionReply: ...


def run_vision_check(llm: VisionModel, out: TextIO | None = None) -> bool:
    """One real vision request with a generated picture. Nothing of the screen is involved."""
    from ghost.tools.desktop import perception

    out = out if out is not None else sys.stdout

    def line(ok: bool, text: str) -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {printable(text)}", file=out)
        return ok

    png = perception.encode_png(perception.sample_marked_picture(_VISION_NUMBER))
    try:
        reply = llm.describe(png, _VISION_ASK, _VISION_SYSTEM)
    except LLMError as e:
        return line(False, f"the vision request failed ({e.kind}): {e}")
    if perception.parse_mark(reply.text, {_VISION_NUMBER}) == _VISION_NUMBER:
        return line(
            True,
            f"the vision model read the number in a made-up picture ({reply.seconds:.1f}s, "
            f"{reply.usage.total_tokens} tokens)",
        )
    return line(
        False, f"the vision model did not answer with {_VISION_NUMBER}: {reply.text[:80]!r}"
    )


def run_check(llm: ChatModel, registry: ToolRegistry, out: TextIO | None = None) -> bool:
    out = out if out is not None else sys.stdout
    tool = registry.get(_TOOL)
    if tool is None:
        raise ValueError(f"{_TOOL} is not registered")
    tools, _ = build_tools([tool])
    name = model_name(_TOOL)
    last: Reply | None = None

    def line(ok: bool, text: str) -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {printable(text)}", file=out)
        return ok

    messages = [
        {"role": "system", "content": "You can call tools. Follow the user's instruction."},
        {"role": "user", "content": _ASK},
    ]
    try:
        first = last = llm.chat(messages, tools)
    except LLMError as e:
        return line(False, f"request 1 failed ({e.kind}): {e}")
    line(True, f"the API answered (model call took {first.seconds:.1f}s)")
    call = next((c for c in first.tool_calls if c.name == name), None)
    if call is None:
        return line(False, "the model did not call fs__move_batch (it answered in text)")
    try:
        parsed = tool.args_model.model_validate_json(call.arguments)
    except ValidationError as e:
        return line(False, f"the call does not match our schema: {e.error_count()} problem(s)")
    line(True, f"a valid call for the nested schema ({len(parsed.moves)} move(s) in the arguments)")

    messages += [
        assistant_message(first.text, [(call.id, call.name, call.arguments)]),
        {
            "role": "tool",
            "tool_call_id": call.id,
            "content": json.dumps({"tool": name, "ok": True, "status": "ok", "verified": True}),
        },
    ]
    try:
        second = last = llm.chat(messages, tools)
    except LLMError as e:
        return line(False, f"the tool result was refused ({e.kind}): {e}")
    ok = line(True, "the model accepted a tool result and answered")

    if last.rate_limit:
        print("  Rate limits reported by the provider:", file=out)
        for key, value in sorted(last.rate_limit.items()):
            print(f"    {key}: {value}", file=out)
    print(
        f"  Tokens used by this check: {first.usage.total_tokens + second.usage.total_tokens}",
        file=out,
    )
    return ok
