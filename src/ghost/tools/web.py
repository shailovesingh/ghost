"""`web.search`: the words leave this computer, the results come back as untrusted data (D65).

Runs in the host (the box has no network). The service is Tavily, and without
`GHOST_TAVILY_API_KEY` there is no search: one HTTPS POST with the stdlib to a host fixed here, no
redirects (`http.client` follows none) and no proxy from the environment.

Error messages are fixed text: an exception from a library can quote the request, and the
request holds the key.
"""

from __future__ import annotations

import http.client
import json
import unicodedata
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ghost.security.approval import printable, shows_nothing
from ghost.stoppable import Check, exchange
from ghost.tools.base import (
    WEB_SEARCH,
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
)
from ghost.tools.browser import MAX_SEARCHES

TAVILY = "Tavily (api.tavily.com)"
TAVILY_HOST = "api.tavily.com"

RESULTS = 5
TITLE_CHARS, URL_CHARS, EXTRACT_CHARS = 150, 300, 700
TIMEOUT_S = 15.0  # for the whole search
MAX_ANSWER = 1 << 20  # bytes


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=200)

    @field_validator("query")
    @classmethod
    def _one_visible_line(cls, v: str) -> str:
        # What the owner reads in the question must be what is sent: nothing invisible.
        if any(map(shows_nothing, v)) or printable(v) != v or not v.strip():
            raise ValueError("one line of visible text, without control or invisible characters")
        return v


# --- the service -----------------------------------------------------------------------------


class _Hit(BaseModel):
    model_config = ConfigDict(strict=True)

    title: str = ""
    url: str
    content: str = ""


class _Answer(BaseModel):
    model_config = ConfigDict(strict=True)

    results: list[_Hit]


def _tavily_connection() -> http.client.HTTPConnection:  # tests point this at a local fake
    return http.client.HTTPSConnection(TAVILY_HOST, timeout=TIMEOUT_S)


def search(key: str, query: str, check: Check) -> list[dict[str, str]]:
    body = json.dumps(
        {"query": query, "search_depth": "basic", "auto_parameters": False, "max_results": RESULTS}
    )
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        status, data = exchange(
            _tavily_connection(),
            "/search",
            body,
            headers,
            lambda response: (response.status, response.read(MAX_ANSWER + 1)),
            check,
            TIMEOUT_S,
            late=f"the search did not answer within {TIMEOUT_S:.0f}s",
            stopped="the search was stopped before it was sent",
        )
    except ToolError:
        raise
    except Exception as e:  # never its text: a bad header value would quote the key
        raise ToolError(f"Tavily could not be reached ({type(e).__name__})") from None
    if status in (401, 403):
        raise ToolError("Tavily refused the key: check GHOST_TAVILY_API_KEY")
    if status in (429, 432, 433):
        raise ToolError("Tavily's limit is reached (too many requests, or no credits left)")
    if status != 200:
        raise ToolError(f"Tavily answered HTTP {status}")
    if len(data) > MAX_ANSWER:
        raise ToolError("Tavily's answer was larger than 1 MiB")
    try:
        answer = _Answer.model_validate_json(data)
    except ValidationError:
        raise ToolError("Tavily's answer had an unexpected shape") from None
    return [{"title": h.title, "url": h.url, "extract": h.content} for h in answer.results]


# --- the tool --------------------------------------------------------------------------------


def _clean(text: str, cap: int) -> str:
    """One line, without control or invisible characters, cut to `cap`."""
    kept = (
        " " if c.isspace() else c for c in text if c.isspace() or unicodedata.category(c)[0] != "C"
    )
    return " ".join("".join(kept).split())[:cap]


def _address(text: str) -> str | None:
    """An `http` or `https` address, as text, or None."""
    url = _clean(text, URL_CHARS)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    ok = parts.scheme in ("http", "https") and parts.netloc and " " not in url
    return url if ok else None


def clean_results(raw: list[dict[str, str]]) -> list[dict[str, str]]:
    out = []
    for r in raw:
        if (url := _address(r.get("url", ""))) is None:
            continue
        out.append(
            {
                "title": _clean(r.get("title", ""), TITLE_CHARS),
                "url": url,
                "extract": _clean(r.get("extract", ""), EXTRACT_CHARS),
            }
        )
    return out[:RESULTS]


def _run(args: SearchArgs, ctx: ToolContext) -> dict[str, Any]:
    web = ctx.web
    assert web is not None and web.searcher is not None  # the policy refuses it when it is off
    ctx.check()
    results = clean_results(web.searcher(args.query, ctx.check))
    return {"query": args.query, "service": web.search_service, "results": results}


def _describe(args: SearchArgs, paths: Mapping[str, str]) -> list[str]:
    return [
        f"search the web for: {args.query}",
        f"service: {paths['service']}",
        f"Later searches in this task are not asked again (at most {MAX_SEARCHES} in all). "
        "Their words are shown in the steps.",
    ]


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name=WEB_SEARCH,
            description="Search the web. Returns up to 5 results: title, url and an extract.",
            args_model=SearchArgs,
            risk=RiskTier.R1,
            run=_run,
            describe=_describe,
            single_operation=True,
        )
    )
