"""The `browser.*` tools. Platform-neutral: they call only the `BrowserSession`.

Every tool that changes anything follows the same three steps (as the desktop tools do):

1. the policy resolves each `WebUrl`/`WebRef` into an identity line and applies the rules
   (security/browser): only https to port 443, an approved site, a field Ghost may fill, a frame of
   the page's own site;
2. the owner approves the lines; the hash covers exactly them;
3. just before acting the tool resolves them *again* and refuses if anything differs, then acts.

A page that leaves the approved site (a redirect, a script, a button) gives the model no text, only
the new site and address (decision D27).
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from pydantic import Field, field_validator, model_validator

from ghost.security.browser import (
    FILL_FIELDS,
    FILL_TEXT,
    FILL_TOTAL,
    MAX_LINK,
    WebDenied,
    check_url,
    click_notice,
    current_page,
    host_key,
    live_address,
    recheck,
    shown_address,
    stopped_data,
    stopped_text,
    unapproved,
)
from ghost.tools.base import (
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
    Verification,
    WebRef,
    WebUrl,
)
from ghost.tools.browser import BrowserSession, Navigation, WebState

PIECE_BUDGET = 3800  # characters of page text per result, after JSON escaping (the cap is 6,000)
URL_SHOWN = 500
SETTLE_SECONDS = 0.5  # how long a click that names a new site waits for a script to send its form
_NOT_CHECKED = "effect not checked; read the page to see what happened"


def _web(ctx: ToolContext) -> WebState:
    if ctx.web is None or not ctx.web.enabled:
        raise ToolError("the browser is off (GHOST_BROWSER=false)", denied=True)
    return ctx.web


def _session(ctx: ToolContext) -> BrowserSession:
    session = _web(ctx).current()
    if session is None:
        raise ToolError("no page is open: call browser.open first")
    return session


def _timeout(ctx: ToolContext) -> float:
    """Seconds one browser step may take: the page timeout, and never past the executor's
    deadline."""
    return max(1.0, min(20.0, ctx.deadline - time.monotonic()))


def _stop_error(nav: Navigation) -> ToolError:
    """The refusal for a window that Ghost stopped (D39): the request was not sent."""
    return ToolError(stopped_text(nav.stopped), {"stopped": stopped_data(nav.stopped)}, denied=True)


def _join(before: Navigation, nav: Navigation) -> Navigation:
    """The stops of an earlier moment and of this step, together: none may go unrecorded."""
    return Navigation(stopped=before.stopped + nav.stopped, opened=nav.opened)


def _note(data: dict[str, Any], text: str) -> None:
    """Add a sentence to `data["notice"]`: the executor writes it into the audit row too."""
    data["notice"] = f"{data['notice']}; {text}" if data.get("notice") else text


def _with_stops(data: dict[str, Any], nav: Navigation) -> dict[str, Any]:
    """Tell the model, and the audit record, about requests that were stopped without the action
    failing (a page that tried to leave by itself while nobody was looking)."""
    if nav.stopped:
        data["stopped"] = stopped_data(nav.stopped)
        data["stopped_note"] = stopped_text(nav.stopped)
        _note(data, stopped_text(nav.stopped))
    return data


# --- text in pieces ------------------------------------------------------------------------


def _cost(text: str) -> int:
    """How many characters `text` takes inside a JSON string (quotes and newlines are escaped)."""
    return len(json.dumps(text, ensure_ascii=False)) - 2


def _fit(line: str, budget: int) -> int:
    """The longest prefix of `line` that costs at most `budget`."""
    used = 0
    for i, ch in enumerate(line):
        used += _cost(ch)
        if used > budget:
            return i
    return len(line)


def piece(text: str, start: int, find: str | None) -> dict[str, Any]:
    """One piece of `text` that fits the result cap, and what is needed to continue.

    `start` is a character offset into the full text. Without `find` the piece is whole lines from
    there (a longer single line is cut in the middle). With `find` it is the lines at or after
    `start` that contain the text (case-insensitive), each with a line before and after. Either way
    `next_start` is where to continue, or None if this was the end."""
    total = len(text)
    out: dict[str, Any] = {"total_chars": total}
    start = min(start, total)
    if find is None:
        end, used = start, 0
        while end < total:
            nl = text.find("\n", end)
            stop = total if nl < 0 else nl + 1
            cost = _cost(text[end:stop])  # the newline at its end counts as two
            if used + cost > PIECE_BUDGET:
                if end == start:  # one very long line: cut inside it
                    end = start + _fit(text[start:stop], PIECE_BUDGET)
                break
            used, end = used + cost, stop
        out |= {"start": start, "text": text[start:end], "next_start": end if end < total else None}
        return out

    lines, pos = [], 0
    for line in text.split("\n"):
        lines.append((pos, line))
        pos += len(line) + 1
    needle = find.lower()
    hits = [i for i, (_, line) in enumerate(lines) if needle in line.lower()]
    later = [i for i in hits if lines[i][0] >= start]
    shown: dict[int, str] = {}  # line number -> text
    used, last_hit = 0, None
    for i in later:
        wanted = [j for j in (i - 1, i, i + 1) if 0 <= j < len(lines) and j not in shown]
        cost = sum(_cost(lines[j][1]) + 2 for j in wanted)  # a newline is two characters in JSON
        if used + cost > PIECE_BUDGET:
            if shown:
                break
            wanted, cost = [i], PIECE_BUDGET  # the first match alone is too big: cut it
            shown[i] = lines[i][1][: _fit(lines[i][1], PIECE_BUDGET - 2)]
        else:
            shown.update({j: lines[j][1] for j in wanted})
        used += cost
        last_hit = i
    after = [i for i in later if last_hit is not None and i > last_hit]
    out |= {
        "find": find,
        "start": start,
        "text": "\n".join(shown[j] for j in sorted(shown)),
        "matches_in_page": len(hits),
        "matches_shown": sum(1 for i in later if i in shown),
        "next_start": lines[after[0]][0] if after else None,
    }
    return out


def _elsewhere(data: dict[str, Any], url: str) -> dict[str, Any]:
    """The page is on a site the owner has not approved: the model learns the site and the start
    of the address (once, here, inside the untrusted data), never the query, and no text."""
    data["url"] = shown_address(url)
    data["text"] = None
    data["note"] = unapproved(url)
    return data


def _page_data(
    ctx: ToolContext,
    session: BrowserSession,
    *,
    start: int = 0,
    find: str | None = None,
    status: int | None = None,
    requested: str | None = None,
    nav: Navigation | None = None,
    ran: bool = False,
) -> dict[str, Any]:
    """What the model gets about the page the browser is on *now*: its text if the site is
    approved, otherwise only the site and address. `ran`: an action (a click) has run, so a page
    that leaves the approved site during the read is an answer, not a failure (A109)."""
    web = _web(ctx)
    state = session.state()
    data: dict[str, Any] = {"status": status}
    if nav is not None:
        _with_stops(data, nav)
    if requested is not None:
        data["requested_site"] = requested
    addr = live_address(state.url)
    data["site"] = addr.host if addr else None
    if addr is None or host_key(addr.host) not in web.approved:
        return _elsewhere(data, state.url)
    data["url"] = state.url if len(state.url) <= URL_SHOWN else state.url[:URL_SHOWN] + "..."
    try:
        content = session.read_text(host_key(addr.host), _timeout(ctx))
    except ToolError:
        if not ran:
            raise
        # The page may have left the approved site while it was read (a click whose form was
        # submitted by a script a moment later). Then the answer is the same as for any page on
        # another site, not a failure: the action itself ran (A109).
        now = session.state().url
        gone = live_address(now)
        if gone is not None and host_key(gone.host) in web.approved:
            raise
        data["site"] = gone.host if gone else None
        return _elsewhere(data, now)
    data["title"] = content.title
    return data | piece(content.text, start, find)


# --- browser.open / browser.follow_link (R2) -----------------------------------------------


class OpenArgs(ToolArgs):
    url: WebUrl.open


def _open(args: OpenArgs, ctx: ToolContext) -> dict[str, Any]:
    web = _web(ctx)
    recheck(args, ctx.decided, web)
    address = check_url(args.url)
    session = web.open_session()
    return _go(ctx, session, address.url, host_key(address.host))


def _go(ctx: ToolContext, session: BrowserSession, url: str, site: str) -> dict[str, Any]:
    """Open an address the owner approved. A redirect to another site is stopped before it is
    sent (D39): then the page is not on `site` and the model is told which site it was."""
    before = session.take_navigation()  # what the page tried earlier: told, not this step's
    try:
        state = session.goto(url, _timeout(ctx))
    except ToolError as e:  # a stop explains the failure better than "could not load"
        nav = _join(before, session.take_navigation())
        raise (_stop_error(nav) if nav.stopped else e) from None
    nav = session.take_navigation()
    both = _join(before, nav)
    data = _page_data(ctx, session, status=state.status, requested=site, nav=both)
    if nav.stopped and (data["site"] is None or host_key(data["site"]) != site):
        raise _stop_error(nav)
    return data


def _describe_open(args: OpenArgs, paths: Mapping[str, str]) -> list[str]:
    address = check_url(paths["url"])
    return [
        f"site: {address.host}",
        f"address: {address.url}",
        "the site, and everything it loads, can see your IP address and this address",
    ]


def _verify_load(args: Any, data: dict[str, Any], ctx: ToolContext) -> Verification:
    """The page loaded (a successful HTTP status) and is on the site that was approved."""
    status, site = data.get("status"), data.get("site")
    if status is not None and status >= 400:
        return Verification(ok=False, detail=f"the server answered HTTP {status}")
    if site is None or host_key(site) != data.get("requested_site"):
        return Verification(ok=False, detail="the page ended on another site; no text was read")
    return Verification(ok=True, detail="the page loaded on the approved site")


class FollowLinkArgs(ToolArgs):
    ref: WebRef.link


def _follow_link(args: FollowLinkArgs, ctx: ToolContext) -> dict[str, Any]:
    web = _web(ctx)
    recheck(args, ctx.decided, web)
    session = _session(ctx)
    # Open the address the owner approved: the third line of the identity (no second lookup).
    approved = ctx.decided["ref"].split("\n")[2].removeprefix("address: ")
    address = check_url(approved, limit=MAX_LINK)
    return _go(ctx, session, address.url, host_key(address.host))


def _describe_follow_link(args: FollowLinkArgs, paths: Mapping[str, str]) -> list[str]:
    return [
        *paths["ref"].split("\n"),
        "the site, and everything it loads, can see your IP address and this address",
    ]


# --- browser.read (R1) ---------------------------------------------------------------------


class ReadArgs(ToolArgs):
    start: int = Field(0, ge=0, le=10_000_000)
    find: str | None = Field(None, min_length=1, max_length=200)


def _read(args: ReadArgs, ctx: ToolContext) -> dict[str, Any]:
    try:  # the live page, again: it can have moved since the policy looked
        current_page(_web(ctx))
    except WebDenied as e:
        raise ToolError(e.reason, denied=True) from None
    session = _session(ctx)
    return _page_data(ctx, session, start=args.start, find=args.find, nav=session.take_navigation())


def _describe_read(args: ReadArgs, paths: Mapping[str, str]) -> list[str]:
    return [
        "read the text of the open page" + (f" (lines with {args.find!r})" if args.find else "")
    ]


# --- browser.fill (R2) ---------------------------------------------------------------------


class FillItem(ToolArgs):
    ref: WebRef.fill
    text: str = Field(max_length=FILL_TEXT)

    @field_validator("text")
    @classmethod
    def _plain(cls, v: str) -> str:
        bad = sorted({c for c in v if not c.isprintable() and c not in "\n\t"})
        if bad:
            raise ValueError(f"control characters are not allowed: {[ascii(c) for c in bad]}")
        return v


class FillArgs(ToolArgs):
    fields: list[FillItem] = Field(min_length=1, max_length=FILL_FIELDS)

    @model_validator(mode="after")
    def _small(self) -> FillArgs:
        if sum(len(f.text) for f in self.fields) > FILL_TOTAL:
            raise ValueError(f"at most {FILL_TOTAL} characters in all fields together")
        if len({f.ref for f in self.fields}) != len(self.fields):
            raise ValueError("each field may be given once")
        return self


def _fill(args: FillArgs, ctx: ToolContext) -> dict[str, Any]:
    web = _web(ctx)
    recheck(args, ctx.decided, web)  # every field first: nothing is typed if one is refused
    session = _session(ctx)
    done: list[dict[str, Any]] = []
    for i, item in enumerate(args.fields):
        ctx.check()
        recheck(args, ctx.decided, web, only=f"fields[{i}].ref")  # live type, just before typing
        try:
            session.fill(item.ref, item.text, _timeout(ctx))
            info = session.element(item.ref)
        except ToolError as e:
            raise ToolError(str(e), {"filled": done}) from None
        done.append(
            {
                "ref": item.ref,
                "read_back": info.selected_text if info.tag == "select" else info.value,
            }
        )
    return _with_stops({"filled": done}, session.take_navigation())


def _verify_fill(args: FillArgs, data: dict[str, Any], ctx: ToolContext) -> Verification:
    filled = data.get("filled", [])
    if len(filled) != len(args.fields):
        return Verification(ok=False, detail=f"filled {len(filled)} of {len(args.fields)} fields")
    wrong = [
        f["ref"] for f, item in zip(filled, args.fields, strict=True) if f["read_back"] != item.text
    ]
    if wrong:
        return Verification(ok=False, detail=f"the field value read back differs for {wrong}")
    return Verification(ok=True, detail="every value read back matches")


def _describe_fill(args: FillArgs, paths: Mapping[str, str]) -> list[str]:
    lines = [paths["fields[0].ref"].split("\n")[0]]  # site: ...
    for i, item in enumerate(args.fields):
        lines.append(paths[f"fields[{i}].ref"].split("\n")[1])  # field: <kind> 'label'
        lines.append(f"  types: {item.text!r}")
    site = lines[0].removeprefix("site: ")
    lines.append(f"{site} can see all of this as soon as it is typed, before anything is submitted")
    return lines


# --- browser.click (R3) --------------------------------------------------------------------


class ClickArgs(ToolArgs):
    ref: WebRef.click


def _click(args: ClickArgs, ctx: ToolContext) -> dict[str, Any]:
    web = _web(ctx)
    recheck(args, ctx.decided, web)
    session = _session(ctx)
    before = session.take_navigation()  # a page that moved by itself during the prompt: not ours
    try:
        session.click(args.ref, _timeout(ctx))
    except ToolError as e:
        nav = _join(before, session.take_navigation())
        raise (_stop_error(nav) if nav.stopped else e) from None
    # A script may send the form a moment after the click returned. Only a click that names a site
    # the owner has not approved yet needs the wait (D39); the permission still holds here.
    if web.click_sites - web.approved:
        session.settle(web.click_sites - web.approved, SETTLE_SECONDS, ctx.check)
    nav = session.take_navigation()
    if nav.stopped:  # the click ran, but where it led was not approved
        raise _stop_error(_join(before, nav))
    data = _page_data(ctx, session, nav=before, ran=True)
    if data.get("text") is None:  # it left the approved site: say that the click did happen
        data["note"] = (
            f"{data.get('note', '')}. The click ran and this page is where it led: do not click "
            "again to retry"
        )
    if notice := click_notice(nav.opened, web.click_urls):  # D41: right site, other address
        _note(data, notice)
    return data


def _no_check(args: Any, data: dict[str, Any], ctx: ToolContext) -> Verification | None:
    """D18: what a click did can't be checked generically; the model reads the page."""
    return None


def _describe_click(args: ClickArgs, paths: Mapping[str, str]) -> list[str]:
    return [
        *paths["ref"].split("\n"),
        "Ghost cannot tell what this does: the page decides (it may send, buy or delete)",
    ]


# --- registration --------------------------------------------------------------------------


def register(registry: ToolRegistry) -> None:
    for tool in (
        Tool(
            "browser.open",
            "Open an https address in Ghost's own browser (the user is asked). Returns the first "
            "part of the page text with element refs.",
            OpenArgs,
            RiskTier.R2,
            _open,
            _verify_load,
            _describe_open,
            single_operation=True,
            sends_page_text=True,
        ),
        Tool(
            "browser.follow_link",
            "Open the address of a link, by its ref from browser.read (the user is asked).",
            FollowLinkArgs,
            RiskTier.R2,
            _follow_link,
            _verify_load,
            _describe_follow_link,
            single_operation=True,
            sends_page_text=True,
        ),
        Tool(
            "browser.read",
            "Read the open page as text with element refs, in pieces. start: continue from "
            "next_start. find: only the lines containing that text. Refs are valid until the "
            "next read.",
            ReadArgs,
            RiskTier.R1,
            _read,
            describe=_describe_read,
            single_operation=True,
        ),
        Tool(
            "browser.fill",
            "Type text into fields (refs from browser.read) or choose a drop-down option. Never "
            "password, card, one-time-code or hidden fields. The user is asked.",
            FillArgs,
            RiskTier.R2,
            _fill,
            _verify_fill,
            _describe_fill,
            single_operation=True,
        ),
        Tool(
            "browser.click",
            "Click an element by its ref from browser.read, for example a submit button. The "
            "user is asked every time. Use browser.follow_link for links: a click never opens a "
            "new window or tab, and it may only lead to the site the user approved in the "
            "question (or one already approved).",
            ClickArgs,
            RiskTier.R3,
            _click,
            _no_check,
            _describe_click,
            single_operation=True,
            sends_page_text=True,
        ),
    ):
        registry.register(tool)
