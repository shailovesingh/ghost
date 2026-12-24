"""The browser seam: models, the `BrowserSession` protocol and the per-task state.

Everything platform-neutral (the tools, the policy) talks only to this protocol. The Playwright
implementation lives in `session.py`, the only module that imports `playwright`.

Page text, titles, element labels and addresses are *untrusted text*: any page can call a button
"ignore previous instructions". Prompts print them through `repr` and `printable()`, and the agent
receives them only as labelled data, and only from sites the owner approved (decision D27).
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from ghost.tools.base import ToolError

TEXT_CAP = 200  # longest label / field name / value we hand out
MAX_SEARCHES = 5  # web searches in one task (D65)


class PageState(BaseModel):
    """Where the browser is right now. `status` is the HTTP status of the last `goto` (None when
    unknown, e.g. after a click)."""

    url: str
    status: int | None = None


class Navigation(BaseModel):
    """What the main window tried since the last time it was asked (D39): `stopped` are the
    addresses of document requests that were not sent because their site is not approved, `opened`
    the ones that were sent. Both are addresses as the browser asked for them (untrusted text
    that only the host of is trusted; show them with `shown_address`)."""

    stopped: list[str] = Field(default_factory=list)
    opened: list[str] = Field(default_factory=list)


class PageContent(BaseModel):
    title: str
    text: str  # the page as text with element references, frames of other sites left out


class _Strict(BaseModel):
    """What the probe returns is untrusted input: unknown keys and wrong types are refused."""

    model_config = ConfigDict(extra="forbid", strict=True)


class FormField(_Strict):
    """One thing a form would send. Nothing is cut silently: `name` and `value` are whole up to
    their limit, and `name_length`/`length` are the true sizes (the policy refuses a difference)."""

    name: str = Field(max_length=200)
    name_length: int = Field(0, ge=0)
    type: str = Field(max_length=30)
    value: str = Field(max_length=50_000)  # empty for a secret field: the value never leaves
    secret: bool = False
    length: int = Field(0, ge=0)  # the true length (a secret's: how many characters it holds)
    checked: bool | None = None  # a checkbox or radio button; None for everything else
    unreadable: bool = False  # a custom form element: what it sends can't be read


class Submitter(_Strict):
    """The name and value the clicked button itself sends (whole, with their true lengths)."""

    name: str = Field(max_length=200)
    name_length: int = Field(0, ge=0)
    value: str = Field(max_length=50_000)
    value_length: int = Field(0, ge=0)


class FormInfo(_Strict):
    action: str = Field(max_length=100_000)  # resolved address the form sends to
    method: str = Field(max_length=10)  # get / post / dialog
    fields: list[FormField] = Field(default_factory=list, max_length=100)
    more_fields: int = 0  # fields past the 100 the probe lists: the form is refused
    submitter: Submitter | None = None


class EnclosingForm(_Strict):
    """A form a clicked element sits in without belonging to it (a component button in a shadow
    root, a `div` button): a script may send it."""

    action: str = Field(max_length=100_000)
    method: str = Field(max_length=10)


class ElementInfo(_Strict):
    """What the page itself says about one element, read just now (never from the model). For a
    click it describes the element that reacts (see probe.js), not the one that was named."""

    ref: str
    frame_url: str  # the document the element lives in: the browser's value, not the page's
    tag: str = Field(max_length=30)  # lower case: a, button, input, select, textarea, div, ...
    type: str = Field(max_length=30)  # the `type` attribute, lower case ("" when absent)
    role: str = Field(max_length=30)  # the `role` attribute, lower case
    label: str = Field(max_length=200)  # aria-label / value / visible text / title ...
    label_length: int = Field(0, ge=0)  # the true length of the label (it can be cut at 200)
    href: str | None = Field(None, max_length=100_000)  # the address, if the element is a link
    outer_href: str | None = Field(None, max_length=100_000)  # the link it is inside, if any
    value: str | None = Field(None, max_length=500)  # of a field; None for other elements, secrets
    secret: bool = False  # a password, card or one-time-code field: the value is not read
    selected_text: str | None = Field(None, max_length=200)  # the chosen option of a drop-down
    disabled: bool = False
    readonly: bool = False
    submit: bool = False  # clicking it submits its form
    form: FormInfo | None = None
    enclosing_form: EnclosingForm | None = None
    contains_controls: bool = False  # it holds other buttons, links or fields (or cannot be seen)


class BrowserSession(Protocol):
    """One Ghost browser with one page. Every method may raise `ToolError` (a plain, fixed message:
    never page text) and must not hand out text of a site it was not told to allow."""

    @property
    def alive(self) -> bool: ...

    def goto(self, url: str, timeout_s: float) -> PageState: ...

    def state(self) -> PageState: ...

    def drain(self) -> None:
        """Decide every request the page started while nobody was looking, now, under the rules
        as they are (called before a browser action widens them: A101)."""
        ...

    def take_navigation(self) -> Navigation:
        """The main window's document requests since the last call, then forget them. The window
        may only go to sites the owner approved (D39); a request to another site is *stopped
        before it leaves* and listed in `stopped`."""
        ...

    def read_text(self, host_key: str, timeout_s: float) -> PageContent:
        """The page as text. Raises if the page is not on `host_key` (as read before, during
        and after), and leaves out frames that are, and values of secret fields."""
        ...

    def element(self, ref: str, mode: str = "self") -> ElementInfo:
        """Facts about an element, read now. `mode`: "self" (the element), "link" (the link it is
        in) or "click" (the element that reacts to a click on it)."""
        ...

    def click(self, ref: str, timeout_s: float) -> None: ...

    def settle(self, sites: Collection[str], seconds: float, check: Callable[[], None]) -> None:
        """After a click: handle the window's events for at most `seconds`, in short slices, so a
        page that submits a form from a script a moment later is decided while the click's
        permission still holds. Ends early once a document request to one of `sites` was opened,
        or any request was stopped. Calls `check` between slices (Stop, Ctrl+C: it raises). Never
        raises for an ordinary page (D39, owner's decision 2026-12-22)."""
        ...

    def fill(self, ref: str, text: str, timeout_s: float) -> None: ...

    def close(self) -> None: ...


@dataclass
class WebState:
    """Everything the web rules remember during one task. It lives in the executor, so it
    holds for every caller (CLI, tests, the agent); the loop only starts and ends a task.

    `approved` holds site keys (host without a leading `www.`) the owner approved by approving an
    `open` or `follow_link`; `private_read` is the D29 flag; `click_urls` is what the approved click
    prompt named. The policy only reads this object, and the browser window may only go to
    `approved` and `click_sites` (D39).
    """

    enabled: bool = False  # GHOST_BROWSER
    factory: Callable[[], BrowserSession] | None = None
    session: BrowserSession | None = None
    approved: set[str] = field(default_factory=set)
    private_read: bool = False
    # The addresses named by the click prompt the owner approved (links, form targets). Their
    # sites may be gone to while that click runs, and not a moment longer: the executor sets this
    # right before the click and clears it right after, whatever happens (D39, A99).
    click_urls: tuple[str, ...] = ()
    # Web search (D65). `searcher(query, check)` sends the words to `search_service`, the line the
    # question names (None: GHOST_WEB_SEARCH is off). `search_approved` is set by the executor
    # after a yes; `searches` counts what was sent in this task.
    searcher: Callable[[str, Callable[[], None]], list[dict[str, str]]] | None = field(
        default=None,
        repr=False,  # it holds the key
    )
    search_service: str = ""
    search_approved: bool = False
    searches: int = 0

    @property
    def click_sites(self) -> frozenset[str]:
        from ghost.security.browser import sites_of  # (it imports this module)

        return sites_of(self.click_urls)

    def drain(self) -> None:
        """Before a browser action widens the rules: decide what the page started meanwhile."""
        if self.session is not None and self.session.alive:
            self.session.drain()

    def current(self) -> BrowserSession | None:
        """The open session, or None if no page was ever opened. A session whose window was closed
        (or whose driver died) is an error: it is not restarted within the task."""
        if self.session is not None and not self.session.alive:
            raise ToolError("the browser window was closed or stopped; start a new task to browse")
        return self.session

    def open_session(self) -> BrowserSession:
        if (session := self.current()) is not None:
            return session
        if not self.enabled or self.factory is None:
            raise ToolError("the browser is off (GHOST_BROWSER=false)")
        self.session = self.factory()
        return self.session

    def end_task(self) -> None:
        """Forget the task (approvals, the private-data flag) and close the browser. Never raises
        for an ordinary failure: a broken browser must not hide the task's record."""
        self.approved = set()
        self.click_urls = ()
        self.private_read = False
        self.search_approved, self.searches = False, 0
        session, self.session = self.session, None
        if session is not None:
            try:
                session.close()
            except Exception:  # close() is documented not to raise; this is the last line
                import logging

                logging.getLogger("ghost.browser").exception("closing the browser failed")
