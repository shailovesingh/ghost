"""Deterministic rules for the browser tools: addresses, approved sites, fields, identity lines.

The policy calls `resolve_web` for every `WebUrl`/`WebRef` argument, the same way it resolves an
`FsPath` or a desktop reference. Nothing here asks the model anything, and everything fails closed:
a page that cannot be inspected is a refusal.

What the owner approves is a text (the *identity line*) built from what the page itself says right
now. The tools build it again just before acting and compare (`recheck`): a page that changed in
between, by itself or during the prompt, is refused. What it cannot cover: a page can still change
the form or its target during the click itself, after the last comparison.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from pydantic import BaseModel

from ghost.tools.base import ToolError, WebArg, iter_web_args
from ghost.tools.browser import BrowserSession, ElementInfo, FormField, FormInfo, WebState

MAX_URL = 500  # an address the agent writes
MAX_LINK = 1000  # an address read from the page (never shortened in the prompt, so bounded)
_LIVE_URL = 100_000  # the page's own address (only parsed, never shown whole)
_SHOWN_FIELDS = 20  # form fields listed in a click prompt; the rest is bound by a fingerprint
_SHOWN_TEXT = 80  # characters of a page-controlled string shown in a prompt
_SHOWN_NAME = 60  # ... of a field name (longer ones are bound by a fingerprint)
_SHOWN_TARGET = 300  # ... of a form target Ghost does not open (a host has at most 253)
FILL_FIELDS = 8  # fields in one `browser.fill`
FILL_TEXT = 500  # characters of one field
FILL_TOTAL = 2000  # characters of all fields together (one prompt must fit a screen)


class WebDenied(Exception):
    """A browser argument is refused by policy. `reason` is safe to show to the caller."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- addresses ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Address:
    url: str  # canonical: https, ASCII host, no port, no user name. This is what is opened
    host: str  # ASCII (punycode) host name, lower case


# Names that are never a public web site. A backstop: the proxy refuses private addresses anyway.
_LOCAL_TLDS = frozenset(
    {"localhost", "local", "internal", "localdomain", "lan", "home", "intranet", "corp", "onion"}
)
_DEVIATIONS = "ß\u03c2\u200c\u200d"  # IDNA 2003 and 2008 treat these differently
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _host(raw: str) -> str:
    """The ASCII form of a host name, or `WebDenied`. International names become `xn--...`, so a
    look-alike letter is visible. A host is a DNS name with a letter-first last label: numeric
    forms (`127.1`, `0x7f.1`, `2130706433`) and IP literals are refused outright."""
    if not raw:
        raise WebDenied("the address has no host name")
    if not raw.isascii() and any(c in raw for c in _DEVIATIONS):
        raise WebDenied(
            "this international name has a letter (ß, ς) or an invisible joiner that standards "
            "spell differently, so it could open another site: give the xn-- form"
        )
    try:
        host = raw.encode("idna").decode("ascii") if not raw.isascii() else raw
    except UnicodeError:
        raise WebDenied("the host name is not a valid international name") from None
    host = host.lower().removesuffix(".")
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(_LABEL.match(x) for x in labels):
        raise WebDenied(
            "the host name is not a public web site name (IP addresses, single names and odd "
            "characters are refused)"
        )
    if not labels[-1][0].isalpha():
        raise WebDenied("the host name looks like an IP address, which is refused")
    if labels[-1] in _LOCAL_TLDS:
        raise WebDenied("local network names are refused")
    for label in labels:
        if label.startswith("xn--"):  # as given: not converted back (that would change faß.de)
            try:
                if not label[4:].encode("ascii").decode("punycode"):
                    raise UnicodeError
            except UnicodeError:
                raise WebDenied("the host name has an invalid international label") from None
    return host


def check_url(raw: str, *, limit: int = MAX_URL) -> Address:
    """Parse an address and refuse everything that is not a plain `https://host/...` to port 443.

    Refused: other schemes (http, file, data, javascript, chrome, ...), a user name or password,
    other ports, IP addresses, backslashes, spaces and control characters, non-ASCII outside the
    host, and addresses longer than `limit`. The result is rebuilt, so what is shown is what is
    opened (the host in ASCII, no default port)."""
    if len(raw) > limit:
        raise WebDenied(f"the address is {len(raw)} characters; the limit is {limit}")
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in raw):
        raise WebDenied("the address contains spaces, control characters or backslashes")
    scheme, colon, rest = raw.partition(":")
    if not colon or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme):
        raise WebDenied("the address must start with https://")
    if scheme.lower() != "https":
        raise WebDenied(f"only https addresses are opened (this is {scheme[:20]!r})")
    if not rest.startswith("//"):
        raise WebDenied("the address must start with https://")
    rest = rest[2:]
    cut = min((i for c in "/?#" if (i := rest.find(c)) >= 0), default=len(rest))
    authority, tail = rest[:cut], rest[cut:]
    if "@" in authority:
        raise WebDenied("a user name in the address is refused (https://good@evil.example)")
    if authority.startswith("["):
        raise WebDenied("IP addresses are refused")
    name, _, port = authority.partition(":")
    if port not in ("", "443"):
        raise WebDenied("only port 443 is allowed")
    if not tail.isascii():
        raise WebDenied("non-ASCII characters outside the host name: percent-encode them")
    host = _host(name)
    if not tail.startswith("/"):
        tail = "/" + tail
    return Address(f"https://{host}{tail}", host)


def host_key(host: str) -> str:
    """`example.com` and `www.example.com` are one site; every other subdomain is another."""
    return host.removeprefix("www.")


def live_address(url: str) -> Address | None:
    """The page's own address as an `Address`, or None if it is not one Ghost would open
    (`about:blank`, a `blob:` page, an address with a port ...): such a page is never approved."""
    try:
        return check_url(url, limit=_LIVE_URL)
    except WebDenied:
        return None


def q(text: str, limit: int = _SHOWN_TEXT, *, total: int = 0) -> str:
    """A page-controlled string for a prompt or an error: whitespace collapsed, cut, then quoted
    and escaped with `repr`, so it can neither end its own line nor imitate one of Ghost's.
    `total` is the true length when `text` is only the start of the page's string (the probe cut
    it): the count of hidden characters then includes the part that was never handed over."""
    collapsed = " ".join(text.split())
    unseen = max(total - len(text), 0)
    more = len(collapsed) - limit + unseen
    return repr(collapsed[:limit]) + (f" (+{more} more characters)" if more > 0 else "")


def _attr(value: str) -> str:
    """An attribute value (`type`, `role`) that is safe to print: short, plain, lower case."""
    return value if re.fullmatch(r"[a-z0-9_-]{1,24}", value) else "?"


# --- the current page ---------------------------------------------------------------------


def tool_denial(name: str, web: WebState | None) -> str | None:
    """Rules about a browser tool as a whole, for every caller. None: no objection."""
    if not name.startswith("browser."):
        return None
    if web is None or not web.enabled:
        return "the browser is off (GHOST_BROWSER=false)"
    if name != "browser.read" and web.private_read:
        return (
            "this task has read file text or window contents; nothing may be sent to the web "
            "for the rest of the task (reading the page you already have open is still allowed)"
        )
    return None


def unapproved(url: str) -> str:
    """The refusal for a page on a site the owner has not approved. Only the site (a checked host
    name) is named: no page text and none of the page's address (decision D27). The model gets
    a short piece of the address once, inside the untrusted data (`shown_address`)."""
    addr = live_address(url)
    where = f"the site {addr.host!r}" if addr else "an address Ghost does not open"
    return (
        f"the page is now on {where}, which the owner has not approved; nothing from it is "
        "shown. Call browser.open with an address to go there: the owner is asked"
    )


def shown_address(url: str, limit: int = 100) -> str | None:
    """For a page that is not approved: its host and the start of its path, never the query or
    the fragment, or None if it is not an address Ghost opens."""
    addr = live_address(url)
    if addr is None:
        return None
    path = addr.url.removeprefix("https://" + addr.host).split("?", 1)[0].split("#", 1)[0]
    return addr.host + (path if len(path) <= limit else path[:limit] + "...")


# --- where the window may go (D39) -------------------------------------------------------


def navigation_allowed(
    url: str, approved: Collection[str], one_click: Collection[str] = ()
) -> bool:
    """May Ghost's browser window request this document right now? Only if its site (the host
    without a leading `www.`) is one the owner approved in this task, or, for one click, one the
    approved click prompt named. An address Ghost does not open (`http:`, a port, an IP address, a
    user name ...) is never allowed. This is the whole rule; it is asked for every document request
    of the main window, at any time (not only during a click), also for each redirect."""
    addr = live_address(url)
    if addr is None:
        return False
    site = host_key(addr.host)
    return site in approved or site in one_click


def sites_of(urls: Iterable[str]) -> frozenset[str]:
    """The sites of addresses that Ghost opens; the others name no site."""
    return frozenset(host_key(a.host) for u in urls if (a := live_address(u)) is not None)


def stopped_text(urls: Sequence[str]) -> str:
    """What the model is told when the window was stopped. Only checked host names (never page
    text) and no more of an address than `shown_address` gives, which is put in the data."""
    hosts = list(dict.fromkeys(a.host for u in urls if (a := live_address(u)) is not None))
    where = (
        "the " + ("site " if len(hosts) == 1 else "sites ") + ", ".join(repr(h) for h in hosts[:3])
        if hosts
        else "an address Ghost does not open"
    )
    return (
        f"Ghost stopped the page from going to {where}, which the owner has not approved; the "
        "request was not sent. Call browser.open with an address to go there: the owner is asked"
    )


def stopped_data(urls: Sequence[str]) -> list[str | None]:
    """The first few stopped addresses as the model may see them: host and the start of the path,
    never the query (None: not an address Ghost opens)."""
    return [shown_address(u) for u in urls[:5]]


def _plain(url: str) -> str:
    """An address without its query and fragment: a GET form adds a query to its target."""
    return url.split("#", 1)[0].split("?", 1)[0]


def click_notice(opened: Sequence[str], named: Sequence[str]) -> str | None:
    """D41: the click went to an approved site but not to the address the prompt named (another
    page of the same site, or what a redirect led to). Not stopped, but said: to the model and in
    the record. None if every request was one the prompt named (or there were none)."""
    promised = {_plain(u) for u in named}
    other = [u for u in dict.fromkeys(opened) if _plain(u) not in promised]
    if not other:
        return None
    said = ", ".join(shown_address(u) or "?" for u in named[:3]) or "no address"
    got = ", ".join(shown_address(u) or "?" for u in other[:3])
    return f"the prompt said {said}; the browser opened {got}"


def current_page(web: WebState | None) -> tuple[BrowserSession, Address]:
    """The live session and its page address, if the page is on an approved site. Raises
    `WebDenied` for no page, a closed browser, an unreadable page or an unapproved site."""
    if web is None or not web.enabled:
        raise WebDenied("the browser is off (GHOST_BROWSER=false)")
    try:
        session = web.current()
    except ToolError as e:
        raise WebDenied(str(e)) from None
    if session is None:
        raise WebDenied("no page is open: call browser.open first")
    try:
        url = session.state().url
    except ToolError as e:
        raise WebDenied(str(e)) from None
    except Exception as e:  # fail closed
        raise WebDenied(f"could not inspect the page ({type(e).__name__})") from None
    addr = live_address(url)
    if addr is None or host_key(addr.host) not in web.approved:
        raise WebDenied(unapproved(url))
    return session, addr


# --- fields -------------------------------------------------------------------------------

_FILLABLE_INPUTS = frozenset(
    {"", "text", "search", "email", "url", "tel", "number", "date", "datetime-local", "month"}
    | {"week", "time"}
)
_NEVER_FILL = {
    "password": "password fields are never filled",
    "hidden": "hidden fields are never filled",
    "file": "file uploads are not allowed",
}


def fill_denial(info: ElementInfo) -> str | None:
    """Why Ghost will not type into this element, or None. Password, payment-card and
    one-time-code fields, hidden fields and uploads are refused for every caller. The type is
    read from the live page; a site can disguise a field, so this is a backstop (the prompt
    shows the text)."""
    if info.secret:
        return "password, payment card and one-time-code fields are never filled"
    if info.tag == "input":
        if info.type in _NEVER_FILL:
            return _NEVER_FILL[info.type]
        if info.type not in _FILLABLE_INPUTS:
            return f"an input of type {_attr(info.type)} cannot be filled (use browser.click)"
    elif info.tag not in ("textarea", "select"):
        return f"only text fields and drop-downs can be filled, not <{_attr(info.tag)}>"
    if info.disabled or info.readonly:
        return "that field is disabled or read-only"
    return None


def _kind(info: ElementInfo) -> str:
    extra = [f"type={_attr(info.type)}"] if info.type else []
    if info.role:
        extra.append(f"role={_attr(info.role)}")
    return f"<{_attr(info.tag)}{' ' + ' '.join(extra) if extra else ''}>"


def same_site(url: str, key: str) -> bool:
    """Is this address on the site `key` (a `host_key`)? The one test for frames, used when
    reading and when acting. `about:blank`, `about:srcdoc`, `data:` and `blob:` frames are never
    on a site: their address does not say who wrote them."""
    addr = live_address(url)
    return addr is not None and host_key(addr.host) == key


def _fingerprint(*parts: str) -> str:
    """A short digest that binds text the prompt can't show whole. Never used for secret values:
    a short secret could be guessed from its digest."""
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", "surrogatepass"))
        h.update(b"\0")
    return h.hexdigest()[:12]


def _real_receiver_visible(action: str) -> None:
    """A form target that is shown, not refused, must still tell who would get the data. For an
    `http(s)` address the receiver is the host: refuse a user name (`https://shop.test:x@evil.test`
    sends to evil.test) and an authority that does not end within what the prompt shows (a host of
    any length could push its real end out of sight). `action` comes from the page's own URL
    parser, so the scheme is lower case and backslashes are already slashes."""
    if not re.match(r"https?://", action, re.IGNORECASE):
        return
    end = min((i for c in "/?#" if (i := action.find(c, 8)) >= 0), default=len(action))
    if "@" in action[:end]:
        raise WebDenied("a form target with a user name in the address is refused (who gets it?)")
    if end >= _SHOWN_TARGET:
        raise WebDenied("a form target with a very long host name is refused (the host is cut)")


def _shown(value: str, limit: int = _SHOWN_TEXT) -> str:
    """A string for a prompt: the start, the true length, and a fingerprint of the whole if the
    start is not all there is (or whitespace was collapsed). Names and values both."""
    out = q(value, limit)
    if len(value) > limit or value != " ".join(value.split()):
        out += f" (fingerprint {_fingerprint(value)})"
    return out


def _field_line(f: FormField) -> str:
    name, kind = _shown(f.name, _SHOWN_NAME), _attr(f.type)
    if f.unreadable and not f.name:
        name = "(no name: it may send entries under names of its own)"
    if f.unreadable:
        value = "(a custom or special field: Ghost cannot read what it sends)"
    elif f.secret:
        value = f"<hidden: a {kind} field, {f.length} characters; its value is not shown>"
    elif f.checked is not None:
        value = f"checked, sends {_shown(f.value)}" if f.checked else "unchecked"
    else:
        value = _shown(f.value)
    return f"  {name} ({kind}): {value}"


def _form_lines(form: FormInfo, info_type: str = "") -> list[str]:
    try:
        target = check_url(form.action, limit=MAX_LINK)
    except WebDenied as e:
        raise WebDenied(f"this form sends to an address Ghost does not open: {e.reason}") from None
    if form.more_fields:
        raise WebDenied("this form has more than 100 fields: too many to show before you approve")
    sub = form.submitter
    if any(
        len(f.name) < f.name_length or (not f.secret and len(f.value) < f.length)
        for f in form.fields
    ) or (
        sub is not None and (len(sub.name) < sub.name_length or len(sub.value) < sub.value_length)
    ):
        raise WebDenied("a name or value in this form is too long to show before you approve")
    lines = [f"form sends to: {target.url} ({_attr(form.method).upper()})"]
    if sub is not None:
        lines.append(f"button sends: {_shown(sub.name, _SHOWN_NAME)} = {_shown(sub.value)}")
    if info_type == "image":  # an image button also sends where it was clicked
        lines.append("button also sends: the click position (x and y, with its name as prefix)")
    lines.append("form fields now:")
    lines += [_field_line(f) for f in form.fields[:_SHOWN_FIELDS]]
    rest = form.fields[_SHOWN_FIELDS:]
    if rest:  # the prompt can't list them all, so the digest binds what they hold
        digest = _fingerprint(
            *(
                part
                for f in rest
                for part in (
                    (f.name, f.type, "secret", str(f.length))
                    if f.secret
                    else (f.name, f.type, f.value, str(f.checked), str(f.unreadable))
                )
            )
        )
        lines.append(f"  (+{len(rest)} more fields not shown; fingerprint {digest})")
    return lines


@dataclass(frozen=True)
class Resolved:
    identity: str  # lines joined with "\n"; what the owner sees and the hash covers
    approves: str | None = None  # the site this approves (an `open` or `follow_link`)
    # The addresses a click prompt names (its link, the link around it, the form's target): the
    # window may go to their sites for this click only (D39). Always shown in `identity`.
    named: tuple[str, ...] = ()


def resolve_web(web: WebState | None, marker: WebArg, value: str) -> Resolved:
    """Resolve one `WebUrl`/`WebRef` argument to its identity line, or raise `WebDenied`."""
    if marker.kind == "url":
        address = check_url(value)
        return Resolved(address.url, host_key(address.host))

    session, page = current_page(web)
    mode = marker.action if marker.action in ("click", "link") else "self"
    try:
        info = session.element(value, mode)
    except ToolError as e:
        raise WebDenied(str(e)) from None
    except Exception as e:  # fail closed
        raise WebDenied(f"could not inspect the element ({type(e).__name__})") from None
    if not same_site(info.frame_url, host_key(page.host)):
        raise WebDenied(
            "that element is inside a frame from another site or a blank frame; Ghost acts "
            "only in frames of this page's own site"
        )
    site = f"site: {page.host}"
    label = q(info.label, total=info.label_length)
    element = f"{_kind(info)} {label}"

    if marker.action == "fill":
        if reason := fill_denial(info):
            raise WebDenied(reason)
        return Resolved("\n".join([site, f"field: {element}"]))

    if marker.action == "link":
        if info.href is None:
            raise WebDenied("that element is not a link")
        target = check_url(info.href, limit=MAX_LINK)
        lines = [
            f"site: {target.host}",
            f"link text: {label} (on the page of {page.host})",
            f"address: {target.url}",
        ]
        return Resolved("\n".join(lines), host_key(target.host))

    # click: `info` describes the element that reacts, which can differ from the one named
    if info.contains_controls:
        raise WebDenied(
            "that element holds, or sits in, other buttons, links, fields or embedded frames (or "
            "a part Ghost cannot look into): use the ref of the one you mean"
        )
    lines = [site, f"click: {element}"]
    named: list[str] = []
    for field, text in (("href", "link goes to"), ("outer_href", "inside a link to")):
        if (href := getattr(info, field)) is not None:  # its address must be one Ghost opens
            try:
                named.append(check_url(href, limit=MAX_LINK).url)
            except WebDenied as e:
                raise WebDenied(f"this is a link Ghost does not open: {e.reason}") from None
            lines.append(f"{text}: {named[-1]}")
    if info.submit and info.form is not None:
        lines += _form_lines(info.form, info.type)  # (it has checked the target)
        named.append(check_url(info.form.action, limit=MAX_LINK).url)
    elif (inner := info.enclosing_form) is not None:  # it belongs to no form, but sits in one
        # Only shown, never a reason to refuse: script-driven sites are full of forms with
        # `javascript:void(0)`, and every button in them would be refused. A submit button's own
        # form and a link keep the strict rule.
        method = _attr(inner.method).upper()
        try:
            named.append(check_url(inner.action, limit=MAX_LINK).url)
            lines.append(f"inside a form that sends to: {named[-1]} ({method})")
        except WebDenied:
            _real_receiver_visible(inner.action)
            lines.append(
                "inside a form with a target Ghost does not open (the browser may still send to "
                f"it): {_shown(inner.action, _SHOWN_TARGET)} ({method})"
            )
    return Resolved("\n".join(lines), named=tuple(named))


def recheck(
    args: BaseModel, decided: Mapping[str, str], web: WebState | None, *, only: str | None = None
) -> None:
    """Just before acting: resolve every web argument again (or just `only`) and compare with
    what was approved. Raises `ToolError(denied=True)` if the page or the address is not the same
    any more."""
    for loc, marker, value in iter_web_args(args):
        if only is not None and loc != only:
            continue
        try:
            now = resolve_web(web, marker, value).identity
        except WebDenied as e:
            raise ToolError(f"{loc}: now denied: {e.reason}", denied=True) from None
        if decided.get(loc) != now:
            raise ToolError(
                f"{loc}: the page changed since it was approved; nothing was done", denied=True
            )
