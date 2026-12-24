"""The LLM gateway: the only module that imports `openai`.

`LLM.chat(messages, tools)` sends one chat-completions request to any OpenAI-compatible endpoint
(Groq by default) and returns a plain `Reply`. It knows nothing about what the tools do, except
that an answer in the exact shape of `finish` is a `finish` call, whatever it was called (A185).
`LLM.describe(png, question, system)` is the one function that looks at a picture (decision D1,
Phase 5): the same client and the same guarantees, the vision model, no tools.

What it guarantees, because the request carries the user's data to a third party:

- the base URL and the key come from Ghost's settings only. The SDK also reads `OPENAI_*`
  environment variables (key, base URL, organisation, project, extra headers); they are hidden
  while the client is built, so a stray variable cannot redirect the key or add headers;
- redirects are not followed, so the key cannot be bounced to another host;
- every outgoing message is passed through `ghost.log.redact` with the key as a known secret
  (a second layer, not a guarantee: only known key shapes are recognised);
- the SDK and HTTP loggers are held at WARNING (at DEBUG they log request bodies). Ghost itself
  logs only the model name, token counts and timing (for a picture: its size, never the picture).

Retries (429, 408, 409, 5xx, connection errors) are the SDK's: it honours `retry-after` and
`retry-after-ms` up to two minutes and then raises instead of waiting longer (checked in
`openai/_base_client.py`, `_calculate_retry_timeout`).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from typing import Any, Protocol

import openai
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, Field, ValidationError

from ghost.agent.messages import FINISH, FinishArgs
from ghost.config import Settings
from ghost.log import redact, scrub

log = logging.getLogger("ghost.llm")

# Groq recommends 0.0-0.5 for tool calling.
TEMPERATURE = 0.2
MAX_COMPLETION_TOKENS = 4096  # an answer can be a whole document (fs.write_text)
# What one request may ask for in all (prompt, about 4 characters a token, plus answer): the free
# plan allows 8,000 tokens a minute, so a large prompt asks for a shorter answer.
REQUEST_TOKENS = 7_800
MIN_COMPLETION_TOKENS = 2048
VISION_MAX_COMPLETION_TOKENS = 512  # an answer about a picture is short (a sentence, or a number)
TIMEOUT_S = 60.0
MAX_RETRIES = 4
_ERROR_CAP = 300
_CHATTY_LOGGERS = ("openai", "httpx", "httpx2", "httpcore", "httpcore2")


class LLMError(Exception):
    """A request failed (after the SDK's retries) or the configuration is unusable.

    `kind` is one of: config, auth, rate_limit, bad_request, tool_rejected, not_found,
    too_large, server, timeout, connection, response. The message never contains the API key.
    `tool_rejected` means the provider refused the model's own tool call (Groq: HTTP 400 with the
    code `tool_use_failed`); the loop tells the model and goes on, every other kind ends a task.
    """

    def __init__(
        self, kind: str, message: str, *, retry_after: float | None = None, generation: str = ""
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after
        self.generation = generation  # what the model wrote, if the provider sent it back


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # the raw JSON text from the model: untrusted, validated by the executor


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


def answer_room(messages: Sequence[Any], tools: Sequence[Any]) -> int:
    """The `max_completion_tokens` of a request with this prompt."""
    prompt = json.dumps([list(messages), list(tools)], ensure_ascii=False, default=str)
    return max(MIN_COMPLETION_TOKENS, min(MAX_COMPLETION_TOKENS, REQUEST_TOKENS - len(prompt) // 4))


class Reply(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None
    seconds: float = 0.0
    # The provider refused this reply, but it was a `finish` under another name (A185). It came
    # without usage numbers: the caller counts its own estimate, as for any refused request (A36).
    refused: bool = False
    rate_limit: dict[str, str] = Field(default_factory=dict)  # x-ratelimit-* headers, if sent


def meant_finish(text: str) -> ToolCall | None:
    """The `finish` call the model meant when it wrote exactly the arguments of `finish` as plain
    text, or as a call of a tool that does not exist (`{"name": "json", "arguments": {...}}`: live,
    after most finished tasks, A185). Strict: any other key or type is not it. It grants nothing:
    `finish` only ends the task, and its evidence is checked like that of any other `finish`."""
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].removeprefix("json").strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict) and value.keys() == {"name", "arguments"}:
            value = value["arguments"]
            if isinstance(value, str):
                value = json.loads(value)
        arguments = json.dumps(value)
        FinishArgs.model_validate_json(arguments)
    except (ValueError, ValidationError, RecursionError):
        return None
    return ToolCall(id=f"ghost_{secrets.token_hex(4)}", name=FINISH, arguments=arguments)


class VisionReply(BaseModel):
    """What the vision model said about one picture. `text` is untrusted: it can repeat any text
    that is visible in the picture."""

    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    seconds: float = 0.0


class ChatModel(Protocol):
    """What the agent loop needs from a model. `LLM` is the real one; tests use a fake."""

    def chat(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> Reply: ...


def redact_messages(messages: Sequence[dict[str, Any]], secrets: Sequence[str]) -> list[Any]:
    """A copy of `messages` with every string value redacted, and lone surrogates (which cannot
    be encoded in the request body) written out as visible escapes."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return redact(scrub(value), secrets)
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        return value

    return clean(list(messages))


@contextmanager
def _sdk_env_hidden() -> Iterator[None]:
    """Hide the SDK's own environment variables while the client is constructed."""
    hidden = {k: v for k, v in os.environ.items() if k.upper().startswith("OPENAI_")}
    for key in hidden:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(hidden)


class LLM:
    def __init__(self, settings: Settings, *, transport: Any = None) -> None:
        """`transport` is for tests only: a fake `httpx2` transport that replaces the network."""
        key = settings.groq_api_key.get_secret_value().strip() if settings.groq_api_key else ""
        if not key:
            raise LLMError("config", "no API key: set GROQ_API_KEY (in .env or the environment)")
        self._secrets = settings.secret_values()  # redacted from everything sent
        self.model = settings.agent_model
        self.vision_model = settings.vision_model
        host = (settings.llm_base_url.host or "").lower()
        # `reasoning_format` is a Groq extension: another provider may refuse the request (D3)
        self._groq = host == "groq.com" or host.endswith(".groq.com")
        for name in _CHATTY_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)
        http_kwargs: dict[str, Any] = {"follow_redirects": False}
        if settings.llm_base_url.scheme == "http":
            # Clear text is allowed only for localhost, because the data then stays on this
            # machine. A proxy variable (HTTP_PROXY) would send it elsewhere, so none is read.
            http_kwargs["trust_env"] = False
        if transport is not None:
            http_kwargs["transport"] = transport
        with _sdk_env_hidden():
            self._client = openai.OpenAI(
                api_key=key,
                base_url=str(settings.llm_base_url),
                timeout=TIMEOUT_S,
                max_retries=MAX_RETRIES,
                http_client=openai.DefaultHttpxClient(**http_kwargs),
            )

    def chat(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]) -> Reply:
        """One request. `tools` are OpenAI-style `{"type": "function", "function": {...}}`."""
        extra: dict[str, Any] = {}
        if tools:
            # parallel_tool_calls=False: one call at a time keeps approvals and audit readable.
            extra = {"tools": list(tools), "tool_choice": "auto", "parallel_tool_calls": False}
        sent = redact_messages(messages, self._secrets)
        can_finish = any(t["function"]["name"] == FINISH for t in tools)
        try:
            raw, completion, seconds = self._request(
                self.model, sent, answer_room(sent, tools), **extra
            )
        except LLMError as e:
            if can_finish and e.kind == "tool_rejected" and (call := meant_finish(e.generation)):
                log.info("a refused reply was the finish call under another name")
                return Reply(tool_calls=[call], refused=True)
            raise
        try:
            reply = self._reply(raw, completion, seconds)
        except (AttributeError, TypeError, ValueError, KeyError):
            # The SDK builds typed objects without strict validation: a 200 with another shape
            # (an HTML page from a proxy, an error object) must still be a clean error.
            raise LLMError("response", "the endpoint's answer had an unexpected shape") from None
        if (
            can_finish
            and not reply.tool_calls
            and reply.finish_reason != "length"
            and (call := meant_finish(reply.text))
        ):
            reply = reply.model_copy(update={"text": "", "tool_calls": [call]})
        usage = reply.usage
        calls = reply.tool_calls
        log.info(
            "llm call",
            extra={
                "model": self.model,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "seconds": round(seconds, 2),
                "tool_calls": len(calls),
            },
        )
        return reply

    def describe(self, png: bytes, question: str, system: str) -> VisionReply:
        """Ask the vision model one question about one picture (a PNG). No tools, a short answer.

        The picture goes into the request as a `data:` URL and nowhere else: it is not logged, and
        it is not passed through `redact` (base64 has no `_`, `-` or white space, so no key shape
        can be in it, and the picture is pixels Ghost itself drew). The words around it (the
        system text and the question) are redacted like every message.
        Groq's `reasoning_format="hidden"` keeps reasoning text out of the answer; it is sent only
        to Groq's own host, so switching provider stays an environment change.
        """
        text_parts = redact_messages(
            [{"role": "system", "content": system}, {"role": "user", "content": question}],
            self._secrets,
        )
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        messages = [
            text_parts[0],
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text_parts[1]["content"]},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            },
        ]
        try:
            raw, completion, seconds = self._request(
                self.vision_model,
                messages,
                VISION_MAX_COMPLETION_TOKENS,
                **({"extra_body": {"reasoning_format": "hidden"}} if self._groq else {}),
            )
        except LLMError as e:
            if e.kind == "not_found":  # Preview models are withdrawn at short notice (D1, D42)
                raise LLMError(
                    "not_found",
                    f"the vision model {self.vision_model!r} was not found (withdrawn or renamed?):"
                    " set GHOST_VISION_MODEL to another vision model",
                ) from None
            raise
        try:
            if not isinstance(completion, ChatCompletion):
                raise TypeError("not a chat completion")
            if not completion.choices:
                raise LLMError("response", "the model returned no choices")
            u = completion.usage
            reply = VisionReply(
                text=scrub(completion.choices[0].message.content or ""),
                usage=Usage(
                    prompt_tokens=u.prompt_tokens,
                    completion_tokens=u.completion_tokens,
                    total_tokens=u.total_tokens,
                )
                if u
                else Usage(),
                seconds=seconds,
            )
        except (AttributeError, TypeError, ValueError, KeyError):
            raise LLMError("response", "the endpoint's answer had an unexpected shape") from None
        log.info(
            "llm vision call",
            extra={
                "model": self.vision_model,
                "picture_bytes": len(png),
                "prompt_tokens": reply.usage.prompt_tokens,
                "completion_tokens": reply.usage.completion_tokens,
                "seconds": round(seconds, 2),
            },
        )
        return reply

    def _request(
        self, model: str, messages: list[Any], max_tokens: int, **extra: Any
    ) -> tuple[Any, Any, float]:
        """One chat-completions request, with the SDK's retries. Returns `(raw, parsed, seconds)`;
        every failure is an `LLMError` whose message never holds the key."""
        started = time.monotonic()
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=model,
                messages=messages,
                temperature=TEMPERATURE,
                max_completion_tokens=max_tokens,
                **extra,
            )
            completion = raw.parse()
        except openai.APIStatusError as e:
            raise self._status_error(e) from None
        except openai.APITimeoutError:
            raise LLMError("timeout", f"the model did not answer within {TIMEOUT_S:.0f}s") from None
        except openai.APIConnectionError:
            raise LLMError("connection", "could not reach the model endpoint") from None
        except openai.OpenAIError as e:
            raise LLMError("response", self._clean(f"{type(e).__name__}: {e}")) from None
        return raw, completion, time.monotonic() - started

    @staticmethod
    def _reply(raw: Any, completion: Any, seconds: float) -> Reply:
        if not isinstance(completion, ChatCompletion):
            raise TypeError("not a chat completion")
        if not completion.choices:
            raise LLMError("response", "the model returned no choices")
        message = completion.choices[0].message
        calls = []
        for i, tc in enumerate(message.tool_calls or []):
            call_id = scrub(tc.id or f"ghost_call_{i}")
            if tc.type == "function":
                args = scrub(tc.function.arguments or "")
                calls.append(ToolCall(id=call_id, name=scrub(tc.function.name), arguments=args))
            else:  # a kind of call Ghost does not offer: let the loop answer it with an error
                calls.append(ToolCall(id=call_id, name=scrub(f"<{tc.type}>"), arguments=""))
        u = completion.usage
        usage = (
            Usage(
                prompt_tokens=u.prompt_tokens,
                completion_tokens=u.completion_tokens,
                total_tokens=u.total_tokens,
            )
            if u
            else Usage()
        )
        return Reply(
            text=scrub(message.content or ""),
            tool_calls=calls,
            usage=usage,
            finish_reason=completion.choices[0].finish_reason,
            seconds=seconds,
            rate_limit={
                k.lower(): v for k, v in raw.headers.items() if k.lower().startswith("x-ratelimit-")
            },
        )

    def _clean(self, text: str) -> str:
        return redact(text, self._secrets)[:_ERROR_CAP]

    def _status_error(self, e: openai.APIStatusError) -> LLMError:
        status = e.status_code
        if status == 400 and e.code == "tool_use_failed":
            # Detected by the error's `code` field, never by its text. The text is only passed on.
            generation = e.body.get("failed_generation") if isinstance(e.body, dict) else None
            return LLMError(
                "tool_rejected",
                self._clean(e.message),
                generation=generation if isinstance(generation, str) else "",
            )
        kind = {
            400: "bad_request",
            401: "auth",
            403: "auth",
            404: "not_found",
            413: "too_large",
            422: "bad_request",
            429: "rate_limit",
        }.get(status, "server" if status >= 500 else "bad_request")
        retry_after = None
        with suppress(ValueError):
            retry_after = float(e.response.headers.get("retry-after", ""))
        return LLMError(kind, self._clean(f"HTTP {status}: {e.message}"), retry_after=retry_after)
