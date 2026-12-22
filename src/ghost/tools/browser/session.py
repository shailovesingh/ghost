"""The Playwright session: Ghost's own Chromium, one page, one temporary profile, one proxy.

This is the only module that imports `playwright` (and it is only imported when a browser tool
first needs a browser). Playwright's sync API must be used from one thread: the executor runs
every tool on the caller's thread, so that holds.

What it guarantees, and how:

- **Own browser, empty profile (D26).** Playwright's Chromium with a fresh profile directory made
  for this task and deleted when it ends (after success, failure and Ctrl+C). It never touches the
  user's Chrome or Edge, and `close()` ends only the processes Playwright started.
- **Chromium's sandbox is on** (`chromium_sandbox=True`: Playwright's default is off).
- **All traffic goes through `proxy.py`** (D28): `--proxy-server`, no local name resolution at all
  (`--host-resolver-rules`), no QUIC, no WebRTC around the proxy. Service workers, downloads,
  permission prompts, pop-ups (closed at once), extra tabs and page dialogs (dismissed by
  Playwright when nobody listens) are all off.
- **Fixed error messages.** Playwright's errors quote the page (selectors, element HTML), so no
  exception text is passed on: only a fixed sentence and, for a load failure, the `net::ERR_` code.
- **Element facts come from a probe in Chromium's isolated world (D38).** Type, label, link and
  form come from a selector engine that Playwright runs in its own script area, next to the page's
  but not shared with it: the page's variables, replaced built-ins and timers do not reach it and
  it cannot be handed another element. It answers with a string that is checked strictly here. A
  page can still *look* like something else: the prompt shows the owner what was read.
- **Closed shadow roots are asked of the browser, not the page.** A script cannot see a closed root
  that HTML or `setHTMLUnsafe` made, so for a click `_ask` asks Chromium through Ghost's own
  debugging-protocol session about the elements the probe listed for that click. The same session
  tells which script area a message came from: only one from an isolated world is taken.
- **The window may only go where the owner approved (D39).** Ghost's own protocol session pauses
  every document request of the main window (`Fetch.requestPaused`, documents only, so also each
  redirect and a form's POST) and asks `allow(url)`: an approved site (or, for one click, the site
  the approved prompt named) is continued, any other is answered with "no content" (204), so the
  request never leaves and the page stays where it was. This holds at any time, also while a
  prompt waits: events are only handled while Ghost calls Playwright, and until then a paused
  request stays paused. Fail closed: no guard, no browser; if the guard breaks later the request
  is refused and the browser is closed. New windows and tabs are not opened at all
  (`--block-new-web-contents`, D40). Not covered, on purpose: frames inside the page and what a
  page sends by script or image (the filter proxy still limits it to public https sites).
- **Where an element lives is not asked of the page.** The address of a frame comes from the
  browser (`owner_frame().url`, `content_frame().url`), never from a script, and blank frames are
  refused. The same test is used when reading and when acting.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright
from pydantic import ValidationError

from ghost.security.browser import host_key, live_address, same_site
from ghost.tools.base import ToolError
from ghost.tools.browser import ElementInfo, Navigation, PageContent, PageState
from ghost.tools.browser.proxy import FilterProxy

log = logging.getLogger("ghost.browser")

NAV_SECONDS = 20.0  # page load timeout (also capped by the executor's deadline)
MAX_TEXT = 200_000  # characters of page text kept
_STALE_PROFILE_SECONDS = 24 * 3600
_SECRET_VALUE_PROBES = 50  # textbox values checked per read; the rest are hidden
_LOAD_GRACE_SECONDS = 5.0  # how long a page gets to finish `load` after `domcontentloaded`

# Test pages: url -> html, or (status, headers, html). A constructor parameter only.
TestPages = Mapping[str, "str | tuple[int, dict[str, str], str]"]

# The probe (probe.js): a selector engine that Playwright runs in its isolated world, in every
# frame (`ghostprobe=click`). It sends the facts `ElementInfo` needs as a console message and never
# the value of a secret field.
_PROBE_JS = (Path(__file__).with_name("probe.js")).read_text(encoding="utf8")
_LOCK_EVAL = (
    "Object.defineProperty(window, 'eval', "
    "{value: window.eval, writable: false, configurable: false, enumerable: false});"
)
_ENGINE = "ghostprobe"
_SETTLE_SLICE_MS = 50  # how long one step of `settle` handles events
_MARK = "ghost-probe"  # the first argument of the probe's message (probe.js has the same value)

# One line of the page text: `- role "name" [ref=e2] [attr]: value`. The name is quoted and escaped,
# so the ref is the one in the brackets after it, never one inside the name.
_LINE = re.compile(
    r'^(?P<indent>\s*)- (?P<role>[a-z]+)(?P<name> "(?:[^"\\]|\\.)*")?'
    r"(?P<attrs>(?: \[[^\]]*\])*)(?P<value>:.*)?$"
)
# Playwright writes a line's key in single quotes when the name has `: `, ` #`, `{`, a backtick ...:
# `- 'textbox "CVC: 3 digits" [ref=e3]': "123"` (a quote inside the key is doubled).
_QUOTED_KEY = re.compile(r"^(\s*- )'((?:[^']|'')*)'(:.*)?$")
_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))", re.DOTALL)
_ESCAPED = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_IFRAME_START = re.compile(r"\s*- '?iframe\b")
_FORMAT = "the page text has a format Ghost does not understand; nothing was read"
_REF = re.compile(r"\[ref=((?:f\d+)?e\d+)\]")
_TEXTBOXES = frozenset({"textbox", "combobox", "searchbox", "spinbutton"})
_MIN_NET = 4  # secrets this short are looked for in two fixed layouts only (see `_leaks`)
_MAX_PROBE = 6_000_000  # characters of a probe answer (100 fields of 50,000 characters)
_UNEXPECTED = "the page returned something unexpected for that element"
_CLOSED = (
    "that element is next to or inside a hidden part of the page (a closed shadow "
    "root) that Ghost cannot look into"
)
_REFERENCE = (
    "that label points to a component that passes the click on to a part inside it (a "
    "reference target) that Ghost cannot describe"
)
_UNCHECKED = "could not check the element for hidden parts of the page; nothing was done"
_MAX_LISTED = 1500  # elements the probe lists for one click (1000 ancestors, 200 copies, a few)
# `mailto:` is the one scheme Chromium hands to the Windows default program without asking. This
# registers a web address as its handler in Ghost's own new profile; the filter refuses it.
# Tested with Chromium 160 and for `mailto` only (see the known limitations).
_PREFERENCES = {
    "custom_handlers": {
        "enabled": True,
        "registered_protocol_handlers": [
            {
                "protocol": "mailto",
                "url": "https://blocked.invalid/?%s",
                "default": True,
                "last_modified": "13370000000000000",
            }
        ],
    }
}


def _unquote(line: str) -> str:
    """The line with its key out of quotes, so `_LINE` reads it like any other."""
    m = _QUOTED_KEY.match(line)
    return m[1] + m[2].replace("''", "'") + (m[3] or "") if m else line


def _unescape(text: str) -> str:
    """Undo the escapes of a quoted value or name (`\\"`, `\\\\`, `\\n`, `\\x07`)."""

    def one(m: re.Match[str]) -> str:
        if m[1] or m[2]:
            return chr(int(m[1] or m[2], 16))
        return _ESCAPED.get(m[3], m[3])

    return _ESCAPE.sub(one, text)


def _norm(text: str) -> str:
    """Whitespace, quotes and backslashes are what quoting changes in a value: leave them out.
    Also the invisible characters: Playwright drops a soft hyphen and a zero-width space from
    names and values and turns a byte-order mark into a space (checked in Chromium 160)."""
    return re.sub(r"[\s\"'\\\u00ad\u200b-\u200d\u2060\ufeff]+", "", text)


class PlaywrightSession:
    """One browser. Build it with a profile folder that Ghost owns; it makes a fresh profile inside
    and removes it in `close()`. `headless`, `test_pages` and `proxy` are for tests only."""

    def __init__(
        self,
        profile_root: Path,
        *,
        allow: Callable[[str], bool],
        headless: bool = False,
        test_pages: TestPages | None = None,
        proxy: FilterProxy | None = None,
    ) -> None:
        self._closed = False
        self._dead = False
        self._navs = 0
        # the guard (D39): `allow(url)` says if the main window may request this document
        self._allow = allow
        self._guard = None
        self._guard_failed = False
        self._main_id: str | None = None
        self._other_ids: set[str] = set()  # frames that are not the main one (checked)
        self._stopped: list[str] = []
        self._opened: list[str] = []
        self._pw = None
        self._ctx = None
        self._proxy = proxy or FilterProxy()
        profile_root.mkdir(parents=True, exist_ok=True)
        _sweep_stale(profile_root)
        self._profile = Path(tempfile.mkdtemp(prefix="profile-", dir=profile_root))
        try:
            (self._profile / "Default").mkdir()
            (self._profile / "Default" / "Preferences").write_text(
                json.dumps(_PREFERENCES), encoding="utf8"
            )
            port = self._proxy.start()
            self._pw = sync_playwright().start()
            # before any page exists: the probe runs in Playwright's isolated world (D38)
            self._pw.selectors.register(_ENGINE, _PROBE_JS, content_script=True)
            self._ctx = self._pw.chromium.launch_persistent_context(
                str(self._profile),
                headless=headless,
                chromium_sandbox=True,  # Playwright's default is off
                proxy={"server": f"http://127.0.0.1:{port}"},
                service_workers="block",
                accept_downloads=False,
                permissions=[],
                no_viewport=not headless,
                ignore_default_args=["--disable-popup-blocking"],
                args=[
                    "--disable-quic",  # UDP can't go through an HTTP proxy
                    # No local name lookups at all: the proxy resolves (and checks) every name.
                    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--deny-permission-prompts",
                    # no new window or tab at all: a request made into one would leave before
                    # Ghost could close it (D40)
                    "--block-new-web-contents",
                ],
            )
            self._ctx.set_default_timeout(NAV_SECONDS * 1000)
            # Playwright's own calls into the page's main world (`owner_frame`, `content_frame`)
            # start through `window.eval`: a page that replaced it makes them answer None (checked
            # with Chromium 160), so such a page could not be used at all. The probe does not need
            # this lock (it runs in the isolated world, where the page's `eval` is not visible).
            self._ctx.add_init_script(_LOCK_EVAL)
            if test_pages:
                self._ctx.route(re.compile(r"https://.*"), _serve_test_pages(test_pages))
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._page.on("framenavigated", self._count_navigation)
            self._start_guard()  # before the first request: without it there is no browser
        except BaseException as e:
            self.close()
            if isinstance(e, Exception):
                raise ToolError(_start_failure(e)) from None
            raise

    # -- the guard (D39) ---------------------------------------------------------------

    _MAX_KEPT = 50  # addresses kept per list; the rest are dropped
    _MAX_ADDRESS = 2000

    def _start_guard(self) -> None:
        """Pause every document request of the main window until `_on_request` has decided. Any
        failure here is a failed start: the caller closes everything."""
        self._guard = self._ctx.new_cdp_session(self._page)
        self._guard.on("Fetch.requestPaused", self._on_request)
        self._guard.on("close", self._guard_closed)  # a guard that is gone pauses nothing (A108)
        self._main_id = self._main_frame_id()
        self._guard.send(
            "Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]}
        )

    def _main_frame_id(self) -> str:
        frame_id = self._guard.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        if not isinstance(frame_id, str):
            raise ValueError("no main frame")
        return frame_id

    def _is_main_frame(self, frame_id: object) -> bool:
        """Does this request belong to the main window's document? An unknown frame is looked up
        again (the page's own frame can be replaced); anything unclear counts as the main one."""
        if not isinstance(frame_id, str) or frame_id == self._main_id:
            return True
        if frame_id in self._other_ids:
            return False
        self._main_id = self._main_frame_id()
        if frame_id == self._main_id:
            return True
        if len(self._other_ids) > 5000:
            self._other_ids.clear()
        self._other_ids.add(frame_id)
        return False

    def _on_request(self, event: dict) -> None:
        """Answer one paused document request: continue it, or stop it before it is sent.

        Fail closed in the *decision*: whatever goes wrong while deciding (a frame lookup, the
        rule, a malformed event, Ctrl+C), the request is refused, the window counts as broken and
        the browser is closed. A failed *answer* is another matter (A100): the page can cancel a
        request while it is held (a newer navigation, a removed frame, `window.stop()`), and
        then Chromium refuses our answer. A request that is gone, or that stays paused, was not
        sent, so that is no broken guard and the browser stays."""
        request_id = event.get("requestId")
        try:
            method, params, url = "Fetch.continueRequest", {"requestId": request_id}, None
            if self._is_main_frame(event.get("frameId")):
                url = event["request"]["url"]
                if not isinstance(url, str):
                    raise TypeError("the request has no address")
                if self._guard_failed or not self._allow(url):
                    self._remember(self._stopped, url)
                    log.info("browser: a request was stopped", extra={"site": _site_of(url)})
                    method, params, url = (
                        "Fetch.fulfillRequest",
                        params | {"responseCode": 204},
                        None,
                    )
        except BaseException as e:  # Ctrl+C included: the request must not be sent
            self._break_guard(request_id)
            if not isinstance(e, Exception):
                raise
            log.exception("browser: the navigation guard failed")
            return
        try:
            self._guard.send(method, params)
        except PlaywrightError:
            # Gone request, or gone guard? One round trip tells (never the error text, A108): a
            # guard that cannot answer a trivial question pauses nothing any more.
            try:
                self._guard.send("Page.getFrameTree")
            except BaseException as e:
                self._break_guard(request_id)
                if not isinstance(e, Exception):
                    raise
                log.exception("browser: the navigation guard is gone")
                return
            log.info("browser: a held request was gone before it was answered")
            return
        except BaseException as e:  # not an answer we understand: do not trust the guard
            self._break_guard(request_id)
            if not isinstance(e, Exception):
                raise
            log.exception("browser: the navigation guard failed")
            return
        if url is not None:
            self._remember(self._opened, url)

    def _remember(self, kept: list[str], url: str) -> None:
        if len(kept) < self._MAX_KEPT:
            kept.append(url[: self._MAX_ADDRESS])

    def _break_guard(self, request_id: object) -> None:
        self._guard_failed = self._dead = True
        with contextlib.suppress(Exception):
            self._guard.send(
                "Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}
            )
        with contextlib.suppress(Exception):
            self._ctx.close()

    def settle(self, sites: Collection[str], seconds: float, check: Callable[[], None]) -> None:
        """See `BrowserSession.settle`. The slices are 50 ms of Playwright's event loop, so the
        guard decides whatever the page started; Ctrl+C lands in a slice."""
        end = time.monotonic() + seconds
        while self.alive and time.monotonic() < end:
            check()
            if self._stopped:
                return
            if any(
                (addr := live_address(url)) is not None and host_key(addr.host) in sites
                for url in self._opened
            ):
                self._load_after(end)  # redirects and the document itself, not for ever
                return
            try:
                self._page.wait_for_timeout(_SETTLE_SLICE_MS)
            except PlaywrightError:  # the window is gone or going: the caller sees it
                return

    def _load_after(self, end: float) -> None:
        left = max(0.05, end - time.monotonic())
        with contextlib.suppress(PlaywrightError):
            self._page.wait_for_load_state("load", timeout=left * 1000)

    def _guard_closed(self, *_: object) -> None:
        """The protocol session of the guard ended while the window lives on: nothing is paused
        any more, so the window is closed (A108). Not an error while Ghost itself closes."""
        if not (self._closed or self._guard_failed):
            log.error("browser: the navigation guard's session ended")
            self._break_guard(None)

    def drain(self) -> None:
        """Let Ghost's protocol session answer every request that is waiting for a decision now.
        The page can have started requests while nobody called Playwright (a prompt, the model
        thinking); they are decided here, under the rules as they are *before* the next action
        widens them (A101)."""
        if not self.alive:
            return
        try:
            self._guard.send("Page.getFrameTree")  # a round trip: earlier events come first
        except BaseException as e:  # a guard that cannot answer this cannot be trusted (A108)
            self._break_guard(None)
            if not isinstance(e, Exception):
                raise
            log.exception("browser: the navigation guard did not answer")

    def take_navigation(self) -> Navigation:
        """The document requests since the last call (see `Navigation`), then forget them."""
        out = Navigation(stopped=self._stopped, opened=self._opened)
        self._stopped, self._opened = [], []
        return out

    # -- helpers -----------------------------------------------------------------------

    def _count_navigation(self, frame) -> None:  # noqa: ANN001
        self._navs += 1

    def _fail(self, e: Exception, what: str) -> ToolError:
        """A fixed sentence for a Playwright failure: its own text quotes the page."""
        if type(e).__name__ == "TargetClosedError" or "has been closed" in str(e)[:200]:
            self._dead = True
            return ToolError("the browser window was closed or stopped")
        if isinstance(e, PlaywrightTimeout):
            return ToolError(f"{what}: timed out")
        code = re.search(r"net::ERR_[A-Z0-9_]+", str(e))
        return ToolError(f"{what}" + (f" ({code.group()})" if code else ""))

    @staticmethod
    def _ms(timeout_s: float) -> float:
        return max(500.0, min(timeout_s, NAV_SECONDS) * 1000)

    def _reap(self) -> None:
        """No extra tabs: close every page that is not ours (pop-ups, `target=_blank`)."""
        for page in list(self._ctx.pages):
            if page is not self._page:
                with contextlib.suppress(PlaywrightError):
                    page.close()

    def _settle(self, timeout_s: float = 3.0) -> None:
        """Let a navigation that is under way finish committing; this also delivers the events
        that arrived while Ghost waited (a self-navigation, a pop-up)."""
        try:
            self._page.wait_for_load_state("domcontentloaded", timeout=self._ms(timeout_s))
        except PlaywrightTimeout:
            raise ToolError("the page is still loading; try again in a moment") from None
        except PlaywrightError as e:
            raise self._fail(e, "could not read the page") from None
        self._reap()

    # -- BrowserSession ----------------------------------------------------------------

    @property
    def alive(self) -> bool:
        return not (self._closed or self._dead or self._guard_failed or self._page.is_closed())

    def goto(self, url: str, timeout_s: float) -> PageState:
        if self._guard_failed:  # a broken guard: nothing more happens in this window
            raise ToolError("the browser window was closed or stopped")
        try:
            response = self._page.goto(
                url, wait_until="domcontentloaded", timeout=self._ms(timeout_s)
            )
        except PlaywrightError as e:
            raise self._fail(e, "could not load the page") from None
        # One slow image or script must not turn a readable page into a failure: `load` gets a
        # few seconds more, and the page is used either way.
        with contextlib.suppress(PlaywrightError):
            self._page.wait_for_load_state("load", timeout=_LOAD_GRACE_SECONDS * 1000)
        self._reap()
        return PageState(url=self._page.url, status=response.status if response else None)

    def state(self) -> PageState:
        self._settle()
        return PageState(url=self._page.url)

    # -- elements ----------------------------------------------------------------------

    def _handle(self, ref: str):  # noqa: ANN202
        stale = "that reference is not on the page (references change on every browser.read)"
        try:
            return self._page.get_by_ref(ref).element_handle(timeout=3000)
        except PlaywrightTimeout:
            raise ToolError(stale) from None
        except PlaywrightError as e:
            raise self._fail(e, stale) from None

    def _frame_url(self, handle) -> str:  # noqa: ANN001
        """The address of the frame an element lives in, from the browser. A page can lie about
        its own address (`Function.prototype.call`, a `location` getter); it can't reach this."""
        try:
            frame = handle.owner_frame()
        except PlaywrightError as e:
            raise self._fail(e, "could not inspect the element") from None
        if frame is None:
            raise ToolError("that element is not on the page any more")
        return frame.url

    def _require_own_frame(self, handle) -> None:  # noqa: ANN001
        """Refuse to act in a frame that is not on the page's own site, judged now."""
        addr = live_address(self._page.url)
        if addr is None or not same_site(self._frame_url(handle), host_key(addr.host)):
            raise ToolError(
                "that element is in a frame that is not from this page's site; nothing was done"
            )

    def _probe(self, handle, ref: str, mode: str) -> ElementInfo:  # noqa: ANN001
        """Ask the probe about an element. The probe runs in the isolated world, so the page can
        neither answer in its place nor hand it another element (A81); what is checked here is
        the answer itself (`_element_info`) and, for a click, the browser's own view of the
        elements the probe listed (closed shadow roots, `_listed`)."""
        frame_url = self._frame_url(handle)
        try:
            frame = handle.owner_frame()
            if frame is None:
                raise ToolError(_UNCHECKED)
        except PlaywrightError as e:
            raise self._fail(e, _UNCHECKED) from None
        return self._ask(
            frame,
            lambda: handle.query_selector(f"{_ENGINE}={mode}"),
            "could not inspect the element",
            click=mode == "click",
            parse=lambda raw: _element_info(raw, ref, frame_url),
        )

    def _ask(self, frame, run, failure: str, *, click: bool = False, parse=str):  # noqa: ANN001, ANN202
        """Run `run` (a selector query that wakes the probe) and return `parse(answer)`.

        The answer is one console message that the protocol says came from an isolated world;
        none, or more than one, is refused. This is Ghost's own session on the frame's process,
        opened first, so it sees the message however the page treats `console`. For a click the
        message also carries the list of elements to ask the browser about, which is done here
        while the list is alive: a closed shadow root in any of them refuses the click."""
        try:
            cdp = self._session_for(frame)
        except PlaywrightError as e:
            raise self._fail(e, _UNCHECKED) from None
        interrupted = False
        try:
            said: list[list] = []
            isolated: set[int] = set()
            armed = [False]

            def world(event: dict) -> None:
                made = event.get("context")
                aux = made.get("auxData") if isinstance(made, dict) else None
                if isinstance(aux, dict) and aux.get("type") == "isolated":
                    isolated.add(made.get("id"))

            def heard(event: dict) -> None:
                args = event.get("args")
                first = args[0] if isinstance(args, list) and args else None
                if (
                    armed[0]
                    and event.get("type") == "debug"
                    and event.get("executionContextId") in isolated
                    and isinstance(first, dict)
                    and first.get("type") == "string"
                    and first.get("value") == _MARK
                    and len(said) < 2
                ):
                    said.append(args)

            cdp.on("Runtime.executionContextCreated", world)
            cdp.on(
                "Runtime.executionContextDestroyed",
                lambda e: isolated.discard(e.get("executionContextId")),
            )
            cdp.on("Runtime.executionContextsCleared", lambda e: isolated.clear())
            cdp.on("Runtime.consoleAPICalled", heard)
            cdp.send("Runtime.enable")
            cdp.send("Runtime.discardConsoleEntries")  # what the page logged before is not ours
            armed[0] = True
            try:
                run()
            except PlaywrightError as e:
                raise self._fail(e, failure) from None
            cdp.send("Runtime.evaluate", {"expression": "0"})  # what the probe said has arrived
            armed[0] = False
            if len(said) != 1:
                raise ToolError(_UNCHECKED)
            args = said[0]
            answer = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            if answer.get("type") != "string" or not isinstance(answer.get("value"), str):
                raise ToolError(_UNCHECKED)
            result = parse(answer["value"])  # first: an answer like "cannot tell" has no list
            if click:
                if len(args) != 3 or not isinstance(args[2].get("objectId"), str):
                    raise ToolError(_UNCHECKED)
                if _closed_root_in(self._listed(cdp, args[2]["objectId"])):
                    raise ToolError(_CLOSED)
            elif len(args) != 2:
                raise ToolError(_UNCHECKED)
            return result
        except PlaywrightError as e:
            raise self._fail(e, _UNCHECKED) from None
        except KeyboardInterrupt:
            interrupted = True  # the browser is closed next; detach() would wait for a hung page
            raise
        finally:
            if not interrupted:
                with contextlib.suppress(Exception):
                    cdp.send("Runtime.discardConsoleEntries")  # the listed elements are not kept
                with contextlib.suppress(Exception):
                    cdp.detach()

    def _session_for(self, frame):  # noqa: ANN001, ANN202
        """A protocol session for the process the frame lives in: its own when it has one (a frame
        in another process), else the nearest parent's (frames of one process share a session)."""
        while True:
            try:
                return self._ctx.new_cdp_session(frame)
            except PlaywrightError as e:
                parent = frame.parent_frame
                if parent is None or "separate CDP session" not in str(e):
                    raise
                frame = parent

    @staticmethod
    def _listed(cdp, listing: str) -> Iterator[dict]:  # noqa: ANN001
        """What the browser says about each element the probe listed (`DOM.describeNode`)."""
        props = cdp.send("Runtime.getProperties", {"objectId": listing, "ownProperties": True})
        by_name = {p.get("name"): p.get("value") or {} for p in props.get("result", [])}
        n, deep = (by_name.get(k, {}).get("value") for k in ("n", "nd"))
        over = by_name.get("over", {}).get("value")
        if (
            type(n) is not int
            or type(deep) is not int
            or not 0 < deep <= n <= _MAX_LISTED
            or over is not False
        ):
            raise ToolError(_UNCHECKED)
        for i in range(n):
            object_id = by_name.get(str(i), {}).get("objectId")
            if not isinstance(object_id, str):
                raise ToolError(_UNCHECKED)
            wanted = {"depth": -1, "pierce": True} if i < deep else {"depth": 0}
            yield cdp.send("DOM.describeNode", {"objectId": object_id, **wanted})

    def element(self, ref: str, mode: str = "self") -> ElementInfo:
        handle = self._handle(ref)
        try:
            return self._probe(handle, ref, mode)
        finally:
            with contextlib.suppress(PlaywrightError):
                handle.dispose()

    def click(self, ref: str, timeout_s: float) -> None:
        self._reap()
        handle = self._handle(ref)
        try:
            self._require_own_frame(handle)
            handle.click(timeout=self._ms(timeout_s))
        except PlaywrightError as e:
            raise self._fail(
                e, "could not click (the element is hidden, covered or disabled)"
            ) from None
        finally:
            with contextlib.suppress(PlaywrightError):
                handle.dispose()
        # a click may start a navigation: let it finish, but do not wait for ever
        with contextlib.suppress(PlaywrightError):
            self._page.wait_for_load_state("load", timeout=self._ms(min(timeout_s, 5.0)))
        self._reap()

    def fill(self, ref: str, text: str, timeout_s: float) -> None:
        self._reap()
        handle = self._handle(ref)
        try:
            self._require_own_frame(handle)
            if self._probe(handle, ref, "self").tag == "select":
                handle.select_option(label=text, timeout=self._ms(timeout_s))
            else:
                handle.fill(text, timeout=self._ms(timeout_s))
        except PlaywrightError as e:
            raise self._fail(
                e, "could not fill the field (hidden, disabled or no such option)"
            ) from None
        finally:
            with contextlib.suppress(PlaywrightError):
                handle.dispose()

    # -- page text ---------------------------------------------------------------------

    def read_text(self, host_key_: str, timeout_s: float) -> PageContent:
        for _ in range(2):  # once more if the page moved while it was read
            self._settle()
            before = (self._frame_urls(), self._navs)
            self._require_site(before[0][0], host_key_)
            try:
                snapshot = self._page.aria_snapshot(mode="ai", timeout=self._ms(timeout_s))
                text = self._hide_secrets(self._drop_foreign_frames(snapshot, host_key_))
                title = self._page.title()
                if self._leaks(f"{text}\n- text: {title}", self._secret_values(host_key_)):
                    raise ToolError(
                        "a password or card value would have been in the page text or title; "
                        "nothing was read"
                    )
            except PlaywrightError as e:
                raise self._fail(e, "could not read the page") from None
            self._settle()
            after = (self._frame_urls(), self._navs)
            if after == before:
                self._require_site(after[0][0], host_key_)
                if len(text) > MAX_TEXT:
                    text = text[:MAX_TEXT] + f"\n(page text cut at {MAX_TEXT} characters)"
                return PageContent(title=title[:200], text=text)
        raise ToolError("the page kept changing while it was read; try again")

    def _frame_urls(self) -> list[str]:
        return [f.url for f in self._page.frames]

    @staticmethod
    def _require_site(url: str, key: str) -> None:
        if not same_site(url, key):
            raise ToolError("the page is not on the site that was approved; nothing was read")

    def _frame_site_ok(self, ref: str, key: str) -> bool:
        """Is the frame behind this `iframe` element on the page's own site? The address is the
        browser's (`content_frame().url`). Blank frames are refused. Anything unclear is no."""
        try:
            handle = self._page.get_by_ref(ref).element_handle(timeout=2000)
            try:
                frame = handle.content_frame()
                url = frame.url if frame else ""
            finally:
                handle.dispose()
        except PlaywrightError:
            return False
        return same_site(url, key)

    def _drop_foreign_frames(self, snapshot: str, key: str) -> str:
        """The page snapshot includes the text of every frame. Frames of other sites (and blank
        frames) are replaced by one line: their text may not reach the model (decision D27).
        Fails closed: a line with a frame reference that is not under a frame Ghost checked and
        accepted means the text format is not what this code expects, and the read is refused."""
        out: list[str] = []
        skip_below: int | None = None
        open_frames: list[int] = []  # indents of the accepted frames we are inside
        main: str | None = None  # the prefix of the main frame's references ("", "f1", ...)
        for line in snapshot.split("\n"):
            indent = len(line) - len(line.lstrip(" "))
            if skip_below is not None:
                if indent > skip_below:
                    continue
                skip_below = None
            while open_frames and indent <= open_frames[-1]:
                open_frames.pop()
            m = _LINE.match(_unquote(line))
            ref = _REF.search(m["attrs"]) if m else None
            prefix = ref[1][: ref[1].index("e")] if ref else None
            if main is None:
                main = prefix  # the first reference is the page's own root
            if (m and m["role"] == "iframe" and ref is None) or (
                m is None and _IFRAME_START.match(line)
            ):
                raise ToolError(_FORMAT)
            if m and m["role"] == "iframe":
                if not self._frame_site_ok(ref[1], key):
                    note = "(content from another site, not shown)"
                    out.append(f"{m['indent']}- iframe [ref={ref[1]}]: {note}")
                    skip_below = indent
                    continue
                open_frames.append(indent)
            elif prefix is not None and prefix != main and not open_frames:
                raise ToolError(_FORMAT)  # another frame's reference, not under a checked frame
            out.append(line)
        return "\n".join(out)

    def _hide_secrets(self, text: str) -> str:
        """The page text shows the value of every text box, and a password box is a text box (the
        value can be on the line or on lines below it). Each text box with a value is checked in
        the live page; a secret one (or one that can't be checked) is replaced, with everything
        nested under it."""
        out: list[str] = []
        probed = 0
        skip_below: int | None = None
        for line in text.split("\n"):
            indent = len(line) - len(line.lstrip(" "))
            if skip_below is not None:
                if indent > skip_below:
                    continue
                skip_below = None
            m = _LINE.match(_unquote(line))
            if m and m["role"] in _TEXTBOXES and m["value"] is not None:
                probed += 1
                ref = _REF.search(m["attrs"])
                hide = ref is None or probed > _SECRET_VALUE_PROBES
                if not hide:
                    try:
                        hide = self.element(ref[1]).secret
                    except ToolError:
                        hide = True
                if hide:
                    head = f"{m['indent']}- {m['role']}{m['name'] or ''}{m['attrs']}"
                    out.append(f"{head}: (value not shown)")
                    skip_below = indent
                    continue
            out.append(line)
        return "\n".join(out)

    def _secret_values(self, key: str) -> list[str]:
        """The values of every password, card and one-time-code field of the page's own frames.
        They stay in this process: only `_leaks` sees them, and nothing logs or returns them."""
        values: list[str] = []
        for frame in self._page.frames:
            if not same_site(frame.url, key):
                continue  # its text is not shown anyway
            raw = self._ask(
                frame,
                lambda f=frame: f.query_selector(f"{_ENGINE}=secrets"),
                "could not check the page for passwords",
            )
            try:
                data = json.loads(raw)
                found = _seq(data["values"], 1000)
                if data["complete"] is not True or not all(isinstance(v, str) for v in found):
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                raise ToolError(
                    "could not check the page for passwords; nothing was read"
                ) from None
            values += found
        return values

    @staticmethod
    def _leaks(text: str, values: list[str]) -> bool:
        """Does a secret value still appear in the text (or the title, added as a line)? Quoting
        changes a value (escapes, quotes, white space), so both sides are compared without
        those. A value of four or more characters is looked for anywhere. A shorter one would
        match any page, so it is looked for only at the end of a line (`...: ab`, `- text: ab`):
        the layouts Playwright uses. The removal of the lines under a secret field
        (`_hide_secrets`) is the main defence."""
        # as written, and with the page text's escapes undone; both without whitespace and quotes
        for seen in (text, _unescape(text)):
            lines = [_norm(ln) for ln in seen.split("\n")]
            whole = _norm(seen)
            for v in map(_norm, values):
                if len(v) >= _MIN_NET:
                    if v in whole:
                        return True
                elif v and any(ln.endswith(":" + v) for ln in lines):
                    return True
        return False

    def close(self) -> None:
        """Close the browser, stop the driver and the proxy, delete the profile. Safe to call
        twice, after a crash, and after Ctrl+C killed the driver. A further Ctrl+C while closing
        does not skip a step: every step runs, the profile is deleted, and the interrupt is
        raised again at the end. Never raises anything else."""
        if self._closed:
            return
        self._closed = True
        interrupt: BaseException | None = None
        for step in (
            lambda: self._ctx and self._ctx.close(),
            lambda: self._pw and self._pw.stop(),
            self._proxy.stop,
            lambda: _remove_tree(self._profile),
        ):
            try:
                step()
            except Exception:  # a dead driver raises on close: that is expected
                log.debug("closing the browser: a step failed", exc_info=True)
            except BaseException as e:  # Ctrl+C: finish the other steps first
                interrupt = interrupt or e
        if interrupt is not None:
            raise interrupt


def _site_of(url: str) -> str | None:
    """The checked host of an address, for the log: never page text."""
    addr = live_address(url)
    return addr.host if addr else None


def _seq(items: object, cap: int) -> list:
    """The probe's lists are objects `{"n": 2, "0": ..., "1": ...}` (an array would run the
    page's `Array.prototype`). Anything else is refused."""
    if not isinstance(items, dict):
        raise ValueError("not a list")
    n = items.get("n")
    if type(n) is not int or not 0 <= n <= cap or set(items) != {"n", *map(str, range(n))}:
        raise ValueError("not a list")
    return [items[str(i)] for i in range(n)]


def _closed_root_in(described: Iterator[dict]) -> bool:
    """Is there a closed shadow root in any of the protocol's answers? Their shape is the
    protocol's, not the page's (a page can only fill strings), so a plain walk over it is safe."""
    for answer in described:
        stack: list[object] = [answer]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if item.get("shadowRootType") == "closed":
                    return True
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
    return False


def _element_info(raw: object, ref: str, frame_url: str) -> ElementInfo:
    """The probe's answer is a string made on a page we do not trust: parse it strictly."""
    if not isinstance(raw, str) or len(raw) > _MAX_PROBE:
        raise ToolError(_UNEXPECTED)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or "ref" in data or "frame_url" in data:
            raise ValueError  # those two are Ghost's own: a page may not set them
        if data == {"reference": True}:
            raise ToolError(_REFERENCE)
        if isinstance(data.get("form"), dict):
            data["form"]["fields"] = _seq(data["form"].get("fields"), 100)
        return ElementInfo.model_validate(data | {"ref": ref, "frame_url": frame_url})
    except (ValueError, TypeError, KeyError, ValidationError):
        raise ToolError(_UNEXPECTED) from None


def _serve_test_pages(pages: TestPages):
    def handler(route) -> None:  # noqa: ANN001
        page = pages.get(route.request.url)
        if page is None:
            route.fallback()  # everything else goes to the proxy, which decides
        elif isinstance(page, str):
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=page)
        else:
            status, headers, body = page
            route.fulfill(status=status, headers=headers, body=body)

    return handler


def _start_failure(e: Exception) -> str:
    if "Executable doesn't exist" in str(e):
        return "the browser is not installed: run `uv run playwright install chromium`"
    return f"could not start the browser ({type(e).__name__})"


def _remove_tree(path: Path) -> None:
    """Delete a folder that Chromium may still hold for a moment (Windows). Ctrl+C does not stop
    it half way: the deletion is finished and the interrupt raised afterwards."""
    interrupt: BaseException | None = None
    for _ in range(15):
        try:
            shutil.rmtree(path)
            break
        except FileNotFoundError:
            break
        except OSError:
            try:
                time.sleep(0.3)
            except KeyboardInterrupt as e:
                interrupt = interrupt or e
        except KeyboardInterrupt as e:  # a partly deleted folder: go round again
            interrupt = interrupt or e
    else:
        log.warning("could not delete the browser profile", extra={"path": str(path)})
    if interrupt is not None:
        raise interrupt


def _sweep_stale(root: Path) -> None:
    """Remove profiles older than a day that a killed task left behind. Only folders Ghost made
    (`profile-*` inside its own browser folder)."""
    for old in root.glob("profile-*"):
        try:
            if old.is_dir() and time.time() - old.stat().st_mtime > _STALE_PROFILE_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
