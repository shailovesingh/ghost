"""An in-memory `BrowserSession` for the platform-neutral tests: no browser, no network.

Pages are plain objects the test edits. The fake applies the rules a real session does (the
text of a read is for the approved site only), so the tests exercise the policy and the tools,
not the fake. A test can change the page at any moment (`session.url = ...`), also from inside an
approver, to model a page that moves by itself during a prompt.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ghost.security.browser import host_key, live_address
from ghost.tools.base import ToolError
from ghost.tools.browser import ElementInfo, FormInfo, Navigation, PageContent, PageState


def el(
    ref: str = "e1",
    *,
    tag: str = "input",
    type: str = "text",
    label: str = "Name",
    frame_url: str = "https://shop.test/",
    **kw: Any,
) -> ElementInfo:
    base: dict[str, Any] = {
        "ref": ref,
        "frame_url": frame_url,
        "tag": tag,
        "type": type,
        "role": "",
        "label": label,
        "value": "",
    }
    return ElementInfo(**(base | kw))


def button(ref: str = "e9", label: str = "Order now", form: FormInfo | None = None, **kw: Any):
    return el(ref, tag="button", type="", label=label, value=None, submit=True, form=form, **kw)


def link(ref: str = "e3", label: str = "Next page", href: str = "https://shop.test/next", **kw):
    return el(ref, tag="a", type="", label=label, value=None, href=href, **kw)


@dataclass
class FakePage:
    text: str = "hello"
    title: str = "Shop"
    status: int = 200
    elements: dict[str, ElementInfo] = field(default_factory=dict)
    on_click: dict[str, Callable[[FakeSession], None]] = field(default_factory=dict)


@dataclass
class FakeSession:
    pages: dict[str, FakePage] = field(default_factory=dict)
    redirects: dict[str, str] = field(default_factory=dict)
    url: str = "about:blank"
    is_alive: bool = True
    calls: list[tuple[str, ...]] = field(default_factory=list)
    texts_returned: list[str] = field(default_factory=list)  # every page text handed out
    closed: bool = False
    fail_next: ToolError | None = None
    # what the window "tried" (D39): a test fills these, `take_navigation` hands them out once
    stopped: list[str] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    # -- BrowserSession ------------------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self.is_alive and not self.closed

    @property
    def page(self) -> FakePage:
        return self.pages.get(self.url) or FakePage(text="", title="", status=404)

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error

    def goto(self, url: str, timeout_s: float) -> PageState:
        self.calls.append(("goto", url))
        self._maybe_fail()
        seen = 0
        while url in self.redirects and seen < 5:
            url, seen = self.redirects[url], seen + 1
        self.url = url
        return PageState(url=url, status=self.page.status)

    def state(self) -> PageState:
        self.calls.append(("state",))
        self._maybe_fail()
        return PageState(url=self.url)

    def settle(self, sites, seconds, check) -> None:
        self.calls.append(("settle", frozenset(sites)))

    def drain(self) -> None:
        self.calls.append(("drain",))

    def take_navigation(self) -> Navigation:
        out = Navigation(stopped=self.stopped, opened=self.opened)
        self.stopped, self.opened = [], []
        return out

    def read_text(self, host_key_: str, timeout_s: float) -> PageContent:
        self.calls.append(("read_text", host_key_))
        self._maybe_fail()
        live = live_address(self.url)
        if live is None or host_key(live.host) != host_key_:
            raise ToolError("the page is not on the site that was approved; nothing was read")
        self.texts_returned.append(self.page.text)
        return PageContent(title=self.page.title, text=self.page.text)

    def element(self, ref: str, mode: str = "self") -> ElementInfo:
        self.calls.append(("element", ref))
        self._maybe_fail()
        found = self.page.elements.get(ref)
        if found is None:
            raise ToolError("that reference is not on the page (references change on every read)")
        return found.model_copy(deep=True)

    def click(self, ref: str, timeout_s: float) -> None:
        self.calls.append(("click", ref))
        self._maybe_fail()
        if ref in self.page.on_click:
            self.page.on_click[ref](self)

    def fill(self, ref: str, text: str, timeout_s: float) -> None:
        self.calls.append(("fill", ref, text))
        self._maybe_fail()
        found = self.page.elements[ref]
        if found.tag == "select":
            found.selected_text = text
        else:
            found.value = text

    def close(self) -> None:
        self.closed = True
