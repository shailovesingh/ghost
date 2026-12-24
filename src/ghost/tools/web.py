"""`web.search`: the words leave this computer, the results come back as untrusted data (D65).

Runs in the host (the box has no network). One of two services, never switched on its own:

- **Tavily** if `GHOST_TAVILY_API_KEY` is set: one HTTPS POST with the stdlib to a host fixed
  here, no redirects (`http.client` follows none) and no proxy from the environment.
- **DuckDuckGo** through `ddgs` otherwise. `ddgs` silently uses *every* engine it has if the one
  asked for is missing, so the barrier is Ghost's own `FilterProxy`, limited to one host: whatever
  the package does, a request to anywhere else fails. The proxy is passed explicitly, so
  `DDGS_PROXY` and the other proxy variables have no effect.

Error messages are fixed text: an exception from a library can quote the request, and the
request holds the key.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import socket
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ghost.security.approval import printable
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
from ghost.tools.browser.proxy import FilterProxy

TAVILY = "Tavily (api.tavily.com)"
DUCKDUCKGO = "DuckDuckGo (html.duckduckgo.com)"
TAVILY_HOST = "api.tavily.com"
DUCKDUCKGO_HOST = "html.duckduckgo.com"

RESULTS = 5
TITLE_CHARS, URL_CHARS, EXTRACT_CHARS = 150, 300, 700
TIMEOUT_S = 15.0  # for the whole search
MAX_ANSWER = 1 << 20  # bytes
_SLICE = 0.1

for _name in ("ddgs", "primp"):  # their INFO lines quote requests
    logging.getLogger(_name).setLevel(logging.WARNING)

# `check` raises when the task is stopped or out of time; a search calls it while it waits.
Check = Callable[[], None]


# Characters that count as printable but show as nothing: CGJ, the Hangul fillers, the blank
# Braille pattern and the Khmer inherent vowels (A190). Variation selectors are ranges, below.
_BLANK = "\u034f\u115f\u1160\u3164\uffa0\u2800\u17b4\u17b5"


class SearchArgs(ToolArgs):
    query: str = Field(min_length=1, max_length=200)

    @field_validator("query")
    @classmethod
    def _one_visible_line(cls, v: str) -> str:
        # What the owner reads in the question must be what is sent: nothing invisible.
        hidden = any(
            "\ufe00" <= c <= "\ufe0f"
            or "\U000e0100" <= c <= "\U000e01ef"
            or "\u180b" <= c <= "\u180f"
            or c in _BLANK
            for c in v
        )
        if hidden or printable(v) != v or not v.strip():
            raise ValueError("one line of visible text, without control or invisible characters")
        return v


# --- the two services ------------------------------------------------------------------------


def _wait(work: Callable[[], Any], abort: Callable[[], None], check: Check) -> Any:
    """Run `work` on a thread; stop waiting on Stop, the deadline or after `TIMEOUT_S`, calling
    `abort` to cut its connection."""
    box: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            box.append((True, work()))
        except BaseException as e:  # handed to the waiting thread
            box.append((False, e))

    thread = threading.Thread(target=run, daemon=True, name="ghost-web-search")
    thread.start()
    end = time.monotonic() + TIMEOUT_S
    try:
        while thread.is_alive():
            check()
            if time.monotonic() > end:
                raise ToolError(f"the search did not answer within {TIMEOUT_S:.0f}s")
            thread.join(_SLICE)
    except BaseException:
        abort()
        raise
    ok, value = box[0]
    if not ok:
        raise value
    return value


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


def _tavily(query: str, key: str, check: Check) -> list[dict[str, str]]:
    body = json.dumps(
        {"query": query, "search_depth": "basic", "auto_parameters": False, "max_results": RESULTS}
    )
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    conn = _tavily_connection()
    conn.auto_open = 0  # a closed connection is never reopened to send (A188)
    sock: list[socket.socket] = []
    lock = threading.Lock()  # so an abort either sees the socket or stops the send
    aborted = False

    def work() -> tuple[int, bytes]:
        conn.connect()
        with lock:
            if aborted:  # Stop or the time limit came while connecting: nothing is sent
                conn.close()  # opened after `abort` closed, so closed here (A196)
                raise ToolError("the search was stopped before it was sent")
            sock.append(conn.sock)
        conn.request("POST", "/search", body, headers)
        response = conn.getresponse()
        return response.status, response.read(MAX_ANSWER + 1)

    def abort() -> None:
        nonlocal aborted
        with lock:
            aborted = True
            for s in sock:
                # the plain socket's shutdown: `SSLSocket.shutdown` drops the TLS state first,
                # and a send in that moment would go out unencrypted, key and all (A191)
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(s, socket.SHUT_RDWR)
        conn.close()

    try:
        status, data = _wait(work, abort, check)
    except ToolError:
        raise
    except Exception as e:  # never its text: a bad header value would quote the key
        raise ToolError(f"Tavily could not be reached ({type(e).__name__})") from None
    finally:
        conn.close()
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


def _proxy() -> FilterProxy:  # tests give it a fake resolver and connector
    return FilterProxy(allowed_hosts=frozenset({DUCKDUCKGO_HOST}))


def _duckduckgo(query: str, check: Check) -> list[dict[str, str]]:
    from ddgs import DDGS  # only here: not for a Tavily search, not for `ghost info`

    proxy = _proxy()
    port = proxy.start()
    try:

        def work() -> list[dict[str, Any]]:
            client = DDGS(proxy=f"http://127.0.0.1:{port}", timeout=int(TIMEOUT_S))
            return client.text(query, backend="duckduckgo", max_results=RESULTS)

        found = _wait(work, proxy.stop, check)
        return [
            {
                "title": str(r.get("title", "")),
                "url": str(r.get("href", "")),
                "extract": str(r.get("body", "")),
            }
            for r in found
        ]
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(
            f"DuckDuckGo gave no results ({type(e).__name__}): nothing matched, there is no "
            "network, or it blocked the request"
        ) from None
    finally:
        proxy.stop()


def service_of(key: str) -> str:
    return TAVILY if key else DUCKDUCKGO


def search(key: str, query: str, check: Check) -> list[dict[str, str]]:
    """The one service the question named: Tavily with a key, DuckDuckGo without."""
    return _tavily(query, key, check) if key else _duckduckgo(query, check)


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
