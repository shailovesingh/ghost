"""The LLM gateway: the only module that imports `openai`.

`LLM.chat(messages, tools)` sends one chat-completions request to any OpenAI-compatible endpoint
(Groq by default) and returns a plain `Reply`. It knows nothing about what the tools do.

What it guarantees, because the request carries the user's data to a third party:

- the base URL and the key come from Ghost's settings only. The SDK also reads `OPENAI_*`
  environment variables (key, base URL, organisation, project, extra headers); they are hidden
  while the client is built, so a stray variable cannot redirect the key or add headers;
- redirects are not followed, so the key cannot be bounced to another host;
- every outgoing message is passed through `ghost.log.redact` with the key as a known secret
  (a second layer, not a guarantee: only known key shapes are recognised);
- the SDK and HTTP loggers are held at WARNING (at DEBUG they log request bodies). Ghost itself
  logs only the model name, token counts and timing.

Retries (429, 408, 409, 5xx, connection errors) are the SDK's: it honours `retry-after` and
`retry-after-ms` up to two minutes and then raises instead of waiting longer (checked in
`openai/_base_client.py`, `_calculate_retry_timeout`).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from typing import Any, Protocol

import openai
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, Field

from ghost.config import Settings
from ghost.log import redact, scrub

log = logging.getLogger("ghost.llm")

# Groq recommends 0.0-0.5 for tool calling.
TEMPERATURE = 0.2
MAX_COMPLETION_TOKENS = 2048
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

    def __init__(self, kind: str, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # the raw JSON text from the model: untrusted, validated by the executor


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class Reply(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str | None = None
    seconds: float = 0.0
    rate_limit: dict[str, str] = Field(default_factory=dict)  # x-ratelimit-* headers, if sent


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
        self._key = key
        self.model = settings.agent_model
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
        started = time.monotonic()
        try:
            raw = self._client.chat.completions.with_raw_response.create(
                model=self.model,
                messages=redact_messages(messages, [self._key]),
                temperature=TEMPERATURE,
                max_completion_tokens=MAX_COMPLETION_TOKENS,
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
        seconds = time.monotonic() - started
        try:
            reply = self._reply(raw, completion, seconds)
        except (AttributeError, TypeError, ValueError, KeyError):
            # The SDK builds typed objects without strict validation: a 200 with another shape
            # (an HTML page from a proxy, an error object) must still be a clean error.
            raise LLMError("response", "the endpoint's answer had an unexpected shape") from None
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
        return redact(text, [self._key])[:_ERROR_CAP]

    def _status_error(self, e: openai.APIStatusError) -> LLMError:
        status = e.status_code
        if status == 400 and e.code == "tool_use_failed":
            # Detected by the error's `code` field, never by its text. The text is only passed on.
            return LLMError("tool_rejected", self._clean(e.message))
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
