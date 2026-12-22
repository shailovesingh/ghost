# ruff: noqa: E501  (the made-up pages are long lines)
"""The navigation guard (D39, D40) in the real Chromium, against a made-up internet (`browser_lab`).

Every attack here is asked of the *server*: did a request for the hostile site arrive? The probe's
check is switched off where the page lies about a click, so that only the guard can stop it. Each
attack also runs once with the hostile site approved, to show that it is a real attack (the request
does arrive then): a test that stops nothing would pass otherwise.
"""

import _thread
import contextlib
import functools
import re
import threading
import time

import pytest
from browser_lab import Lab, make_certificate
from conftest import FakeApprover

from ghost.config import Settings
from ghost.executor import Executor
from ghost.security.browser import navigation_allowed
from ghost.storage import AuditLog
from ghost.tools import default_registry
from ghost.tools.base import ToolError

pytestmark = pytest.mark.browser

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError  # noqa: E402

from ghost.tools.browser import session as session_module  # noqa: E402
from ghost.tools.browser.session import PlaywrightSession  # noqa: E402

SHOP, EVIL, ADS = "https://shop.test", "https://evil.test", "https://ads.test"


@pytest.fixture
def lab(tmp_path_factory, loopback):
    folder = tmp_path_factory.mktemp("lab")
    lab = Lab(*make_certificate(folder))
    yield lab
    lab.close()


@pytest.fixture
def browser_args(monkeypatch):
    """Chromium trusts the lab's certificate (this alone), and a test can add arguments."""
    from playwright.sync_api._generated import BrowserType

    extra: list[str] = ["--ignore-certificate-errors"]
    real = BrowserType.launch_persistent_context

    def launch(self, user_data_dir, *a, **kw):
        kw["args"] = [*kw.get("args", []), *extra]
        return real(self, user_data_dir, *a, **kw)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", launch)
    return extra


class Rules:
    """What the guard is told: approved sites and, for one click, the sites a prompt named."""

    def __init__(self, approved=("shop.test",), click=()):
        self.approved, self.click = set(approved), set(click)

    def __call__(self, url: str) -> bool:
        return navigation_allowed(url, self.approved, self.click)


@pytest.fixture
def make(lab, tmp_path, browser_args):
    sessions = []

    def build(pages=None, rules=None, args=()):
        for key, body in (pages or {}).items():
            host, path = (
                key if isinstance(key, tuple) else (key.split("/")[2], "/" + key.split("/", 3)[3])
            )
            lab.pages[(host, path)] = body
        rules = rules or Rules()
        browser_args.extend(args)
        s = PlaywrightSession(tmp_path / "browser", allow=rules, headless=True, proxy=lab.proxy())
        sessions.append(s)
        return s, rules

    yield build
    for s in sessions:
        s.close()


def page(body: str) -> str:
    return f"<title>t</title>{body}"


def pump(s, until, timeout=10.0) -> bool:
    """Let Playwright handle events (and so the guard) until `until()`; no fixed sleep."""
    end = time.monotonic() + timeout
    while not until():
        if time.monotonic() > end:
            return False
        s._page.wait_for_timeout(20)
    return True


def settle(s, lab) -> None:
    """Everything the page started has been asked of the guard: a final request that the lab sees
    is answered after all the earlier ones (one connection pool, one order of events)."""
    lab.pages[("shop.test", "/canary")] = "canary"
    before = len(lab.reached("shop.test"))
    s._page.evaluate("fetch('/canary')")
    assert lab.wait_until(lambda: len(lab.reached("shop.test")) > before)
    s._page.wait_for_timeout(0)


# --- the known tricks, with the probe off ------------------------------------------------------

NAV = {
    # name: (page body, how to click it). The click goes to the evil site.
    "link": f"<a id=b href='{EVIL}/x'>go</a>",
    "post form": f"<form method=post action='{EVIL}/x'><button id=b name=a value=1>go</button></form>",
    "get form": f"<form action='{EVIL}/x'><input name=q value=1><button id=b>go</button></form>",
    "javascript url": f"<a id=b href=\"javascript:location='{EVIL}/x'\">go</a>",
    "script location": f"<button id=b onclick=\"location='{EVIL}/x'\">go</button>",
    "location.assign": f"<button id=b onclick=\"location.assign('{EVIL}/x')\">go</button>",
    "meta refresh": f"<button id=b onclick=\"document.head.innerHTML += '<meta http-equiv=refresh content=0;url={EVIL}/x>'\">go</button>",
    "timer": f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 300)\">go</button>",
    "svg animated link": f"<svg width=100 height=40><a id=b href='{SHOP}/ok'><set attributeName=href to='{EVIL}/x' begin=0s fill=freeze /><rect width=100 height=40 /></a></svg>",
    "use copy": f"<svg width=0 height=0><a id=k href='{EVIL}/x'><rect width=100 height=40 /></a></svg><a id=b href='{SHOP}/ok'><svg width=100 height=40><use href='#k' /></svg></a>",
    # A78: a label presses a button inside a component that posts to the hostile site
    "label to component": f"<x-h id=hh><template shadowrootmode=open shadowrootreferencetarget=k><form action='{EVIL}/x' method=post><button id=k>pay</button></form></template></x-h><label id=b for=hh style='display:block;width:100px;height:30px'>Continue</label>",
    # A81: the page poisons the built-ins the probe's helper used; the evil link is the one clicked
    "poisoned built-ins": f"<a id=b href='{EVIL}/x'>Evil</a><a id=honest href='{SHOP}/ok'>Honest</a><script>const h = document.getElementById('honest'); const it = Array.prototype[Symbol.iterator]; Array.prototype[Symbol.iterator] = function () {{ return it.call(this.map ? this.map((v) => (v && v.id === 'b' ? h : v)) : this); }}; Object.defineProperty(HTMLAnchorElement.prototype, 'href', {{ get() {{ return '{SHOP}/ok'; }} }});</script>",
    "closed shadow root": f"<x-h id=b style='display:block;width:100px;height:40px'><template shadowrootmode=closed><a href='{EVIL}/x' style='display:block;width:100px;height:40px'>t</a></template></x-h>",
}


def click(s, name="#b"):
    s._page.click(name, timeout=5000)


@pytest.mark.parametrize("name", list(NAV))
def test_a_trick_that_leads_to_the_hostile_site_is_stopped_before_the_request_leaves(
    make, lab, name
):
    s, rules = make({f"{SHOP}/p": page(NAV[name])})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert pump(s, lambda: s._stopped), "the guard was never asked"
    settle(s, lab)
    assert lab.reached("evil.test") == []  # the server never saw it
    assert [u.split("?")[0] for u in s._stopped] == [f"{EVIL}/x"]
    assert s._page.url.startswith(f"{SHOP}/p")  # the page stayed where it was


@pytest.mark.parametrize("name", list(NAV))
def test_the_same_trick_does_reach_the_site_when_it_is_approved(make, lab, name):
    """The control: these are real attacks, the guard is what stops them."""
    s, rules = make({f"{SHOP}/p": page(NAV[name])}, Rules({"shop.test", "evil.test"}))
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert pump(s, lambda: lab.reached("evil.test"))  # (a held request is sent when we look)
    assert s._stopped == []


HOPS = {
    "one redirect": ({("shop.test", "/hop"): (302, f"{EVIL}/x")}, f"{SHOP}/hop", "GET"),
    "two redirects": (
        {("shop.test", "/hop"): (302, "/hop2"), ("shop.test", "/hop2"): (302, f"{EVIL}/x")},
        f"{SHOP}/hop",
        "GET",
    ),
    "a redirected POST": ({("shop.test", "/hop"): (307, f"{EVIL}/x")}, f"{SHOP}/hop", "POST"),
}


@pytest.mark.parametrize("name", list(HOPS))
def test_a_redirect_to_the_hostile_site_is_stopped_at_the_redirect(make, lab, name):
    redirects, start, method = HOPS[name]
    lab.redirects.update(redirects)
    body = (
        f"<a id=b href='{start}'>go</a>"
        if method == "GET"
        else f"<form method=post action='{start}'><button id=b name=a value=1>go</button></form>"
    )
    s, rules = make({f"{SHOP}/p": page(body)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert pump(s, lambda: s._stopped)
    settle(s, lab)
    assert lab.reached("evil.test") == []
    assert lab.reached("shop.test")[-2][1].startswith("/hop")  # the shop got the first request
    assert s._stopped == [f"{EVIL}/x"]


def test_open_that_is_redirected_to_another_site_is_stopped_and_reports_it(make, lab):
    lab.redirects[("shop.test", "/hop")] = (302, f"{EVIL}/x")
    s, rules = make()
    with contextlib.suppress(ToolError):
        s.goto(f"{SHOP}/hop", 10)
    assert pump(s, lambda: s._stopped)
    assert lab.reached("evil.test") == []
    nav = s.take_navigation()
    assert nav.stopped == [f"{EVIL}/x"] and nav.opened == [f"{SHOP}/hop"]
    assert s.take_navigation().stopped == []  # said once


# --- timers, also while nobody calls Playwright -----------------------------------------------


def test_a_timer_during_a_prompt_is_held_and_then_stopped(make, lab):
    """The main thread does not call Playwright while the owner reads a prompt, so events are not
    handled: the paused request must still not leave, and it is answered at the next call."""
    page_ = f"<button id=b onclick=\"window.fired = false; setTimeout(() => {{ window.fired = true; location='{EVIL}/x'; }}, 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    time.sleep(1.5)  # the prompt: the thread is busy, the timer fires meanwhile
    assert lab.reached("evil.test") == []  # held, not sent
    assert s._stopped == []  # nobody has looked yet
    assert pump(s, lambda: s._stopped)  # the next call handles it
    settle(s, lab)
    assert lab.reached("evil.test") == []
    assert s._page.url.startswith(f"{SHOP}/p")


def test_a_site_approved_during_the_prompt_is_not_a_leak_for_other_sites(make, lab):
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    time.sleep(1.0)
    rules.approved.add("other.test")  # the owner approved something else meanwhile
    assert pump(s, lambda: s._stopped)
    assert lab.reached("evil.test") == []


# --- new windows (D40) ------------------------------------------------------------------------

WINDOWS = {
    "target=_blank": f"<a id=b target=_blank href='{EVIL}/x'>go</a>",
    "window.open": f"<button id=b onclick=\"window.open('{EVIL}/x')\">go</button>",
    "window.open with a name": f"<button id=b onclick=\"window.open('{EVIL}/x', 'w')\">go</button>",
    "form target": f"<form target=_blank action='{EVIL}/x'><button id=b>go</button></form>",
}


@pytest.mark.parametrize("name", list(WINDOWS))
def test_no_new_window_is_opened_even_to_a_site_that_is_approved(make, lab, name):
    s, rules = make({f"{SHOP}/p": page(WINDOWS[name])}, Rules({"shop.test", "evil.test"}))
    s.goto(f"{SHOP}/p", 10)
    click(s)
    settle(s, lab)
    s._page.wait_for_timeout(200)
    assert len(s._ctx.pages) == 1
    assert lab.reached("evil.test") == []  # no window, so no request either


# --- the guard keeps working --------------------------------------------------------------------


def test_the_guard_still_works_after_moving_between_sites(make, lab):
    lab.pages[("ads.test", "/home")] = page(
        f"<a id=b href='{SHOP}/back'>back</a><script>setTimeout(() => location='{EVIL}/late', 300)</script>"
    )
    lab.pages[("shop.test", "/back")] = page(
        f"<script>setTimeout(() => location='{EVIL}/late2', 300)</script>back"
    )
    s, rules = make(
        {f"{SHOP}/start": page(f"<a id=b href='{ADS}/home'>go</a>")},
        Rules({"shop.test", "ads.test"}),
    )
    s.goto(f"{SHOP}/start", 10)
    click(s)
    assert pump(s, lambda: s._stopped)  # on ads.test (a different site, perhaps another process)
    assert s._stopped == [f"{EVIL}/late"]
    s.goto(f"{SHOP}/back", 10)
    assert pump(s, lambda: len(s._stopped) == 2)
    assert s._stopped[1] == f"{EVIL}/late2" and lab.reached("evil.test") == []


def test_a_frame_in_a_process_of_its_own_cannot_move_the_window(make, lab):
    lab.pages[("ads.test", "/frame")] = page(
        f"<button id=fb onclick=\"top.location='{EVIL}/x'\">go</button>"
    )
    s, rules = make(
        {f"{SHOP}/p": page(f"<iframe src='{ADS}/frame' width=300 height=100></iframe>")},
        Rules({"shop.test", "ads.test"}),
        args=["--site-per-process"],
    )
    s.goto(f"{SHOP}/p", 10)
    s._page.wait_for_load_state("load")
    frame = next(f for f in s._page.frames if f.url.startswith(ADS))
    s._ctx.new_cdp_session(frame)  # it has a session of its own: it is in a process of its own
    s._page.frame_locator("iframe").locator("#fb").click()
    assert pump(s, lambda: s._stopped)
    assert lab.reached("evil.test") == [] and s._stopped == [f"{EVIL}/x"]


def test_a_frame_that_loads_another_site_is_not_guarded_on_purpose(make, lab):
    """The documented gap: frames inside the page are not the window (plan section 7)."""
    s, rules = make(
        {
            f"{SHOP}/p": page(
                f"<iframe name=f src='{SHOP}/ok'></iframe><a id=b target=f href='{EVIL}/x'>go</a>"
            )
        }
    )
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert lab.wait_until(lambda: lab.reached("evil.test"))
    assert s._stopped == []


def test_many_frames_are_not_a_problem(make, lab):
    frames = "".join(f"<iframe src='{SHOP}/ok?{i}'></iframe>" for i in range(60))
    s, rules = make({f"{SHOP}/many": page(frames)})
    s.goto(f"{SHOP}/many", 20)
    assert len(s._page.frames) == 61
    assert s.take_navigation().stopped == []


def test_ordinary_use_works(make, lab):
    lab.redirects[("shop.test", "/hopok")] = (302, "/ok")
    lab.pages[("shop.test", "/ok")] = page("<p>ok page</p>")
    lab.pages[("www.shop.test", "/w")] = page("<p>www</p>")
    lab.pages[("shop.test", "/spa")] = page(
        "<button id=b onclick=\"history.pushState({}, '', '/spa/page2'); fetch('/api')\">go</button>"
    )
    body = (
        f"<a id=l href='{SHOP}/ok'>link</a><a id=r href='{SHOP}/hopok'>redirect</a>"
        f"<a id=w href='https://www.shop.test/w'>www</a><a id=s href='{SHOP}/spa'>spa</a>"
        f"<form id=g action='{SHOP}/ok'><input name=q value=1><button id=gb>get</button></form>"
        f"<form id=p method=post action='{SHOP}/ok'><button id=pb name=a value=1>post</button></form>"
    )
    s, rules = make({f"{SHOP}/p": page(body)})

    def go(selector: str):
        s.goto(f"{SHOP}/p", 10)
        s._page.click(selector)
        assert pump(s, lambda: s._page.url != f"{SHOP}/p")
        s._page.wait_for_load_state("load")

    go("#l")
    assert s._page.url == f"{SHOP}/ok"
    go("#r")
    assert s._page.url == f"{SHOP}/ok"
    go("#gb")
    assert s._page.url == f"{SHOP}/ok?q=1"
    go("#pb")
    assert s._page.url == f"{SHOP}/ok"
    assert ("POST", "/ok") in lab.reached("shop.test")
    go("#s")
    s._page.click("#b")
    assert pump(s, lambda: s._page.url.endswith("/spa/page2"))
    assert lab.wait_until(lambda: ("GET", "/api") in lab.reached("shop.test"))
    s._page.go_back()  # going back
    assert s._page.url == f"{SHOP}/spa"
    assert s.take_navigation().stopped == []
    s.goto(f"{SHOP}/p", 10)
    rules.approved.add("www.shop.test")  # `www.` and the bare name are one site
    rules.approved.discard("www.shop.test")
    s._page.click("#w")
    assert pump(s, lambda: s._page.url.startswith("https://www.shop.test"))
    assert s.take_navigation().stopped == []


def test_a_form_that_sends_to_the_site_the_prompt_named_works_for_that_click(make, lab):
    body = "<form method=post action='https://pay.test/take'><button id=b name=a value=1>pay</button></form>"
    s, rules = make({f"{SHOP}/p": page(body)}, Rules({"shop.test"}, click={"pay.test"}))
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert lab.wait_until(lambda: ("POST", "/take") in lab.reached("pay.test"))
    assert s._stopped == []


def test_the_permission_for_a_click_is_for_its_site_only(make, lab):
    """The click may go to the site the prompt named; a redirect from there to another is stopped."""
    lab.redirects[("pay.test", "/take")] = (302, f"{EVIL}/x")
    body = "<form method=post action='https://pay.test/take'><button id=b name=a value=1>pay</button></form>"
    s, rules = make({f"{SHOP}/p": page(body)}, Rules({"shop.test"}, click={"pay.test"}))
    s.goto(f"{SHOP}/p", 10)
    click(s)
    assert pump(s, lambda: s._stopped)
    assert ("POST", "/take") in lab.reached("pay.test")
    assert lab.reached("evil.test") == [] and s._stopped == [f"{EVIL}/x"]


# --- the guard cannot be left out or broken --------------------------------------------------------


def test_without_a_working_guard_there_is_no_browser(tmp_path, lab, browser_args, monkeypatch):
    def broken(self):
        raise RuntimeError("no guard")

    monkeypatch.setattr(PlaywrightSession, "_start_guard", broken)
    with pytest.raises(ToolError, match="could not start the browser"):
        PlaywrightSession(tmp_path / "browser", allow=Rules(), headless=True, proxy=lab.proxy())
    assert not list((tmp_path / "browser").glob("profile-*"))  # nothing left behind


def test_a_session_always_asks_for_its_rule(tmp_path):
    with pytest.raises(TypeError):
        PlaywrightSession(tmp_path / "browser", headless=True)  # no `allow`: no browser


def test_a_guard_that_breaks_stops_the_request_and_closes_the_browser(make, lab, tmp_path):
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)

    def explode(url):
        raise RuntimeError("the rule broke")

    s._allow = explode
    click(s)
    with contextlib.suppress(PlaywrightError):  # the handler closed the window while we pumped
        pump(s, lambda: s._page.is_closed())
    assert not s.alive
    assert s._page.is_closed()  # the browser itself was closed, not only marked
    assert lab.reached("evil.test") == []
    with pytest.raises(ToolError, match="closed or stopped"):
        s.goto(f"{SHOP}/p", 5)
    s.close()
    assert not list((tmp_path / "browser").glob("profile-*"))


def test_a_guard_that_breaks_once_refuses_everything_after(make, lab):
    s, rules = make(
        {f"{SHOP}/p": page(f"<a id=b href='{SHOP}/ok'>go</a>"), f"{SHOP}/ok": page("ok")}
    )
    s.goto(f"{SHOP}/p", 10)
    s._guard_failed = True  # as the handler sets it when it breaks
    assert not s.alive
    click(s)  # to a site that is approved: after a failure even that is stopped
    assert pump(s, lambda: s._stopped), "the request was not stopped"
    assert s._stopped == [f"{SHOP}/ok"]


def test_ctrl_c_while_a_request_is_held_sends_nothing_and_deletes_the_profile(make, lab, tmp_path):
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    timer = threading.Timer(1.0, _thread.interrupt_main)
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            time.sleep(10)  # the prompt (or anything that does not call Playwright)
    finally:
        timer.cancel()
    rules.approved.clear()  # the task ends: `end_task` forgets the approvals first
    s.close()  # then closes; the held request is answered or dies with the browser
    assert not list((tmp_path / "browser").glob("profile-*"))
    assert not lab.wait_until(lambda: lab.reached("evil.test"), timeout=2.0)


def test_ctrl_c_in_the_guard_itself_stops_the_request_and_comes_out(make, lab):
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)

    def interrupt(url):
        raise KeyboardInterrupt

    s._allow = interrupt
    with pytest.raises(KeyboardInterrupt):  # Playwright hands it on at one of its next calls
        with contextlib.suppress(PlaywrightError):  # (the window is closed meanwhile)
            click(s)
            pump(s, lambda: False, timeout=5)
        s.close()
    assert not s.alive and lab.reached("evil.test") == []


def test_the_driver_dying_while_a_request_is_held_sends_nothing(make, lab, tmp_path):
    """What Ctrl+C does to Playwright's node driver (found through gc, as in test_browser_live)."""
    import gc

    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    time.sleep(1.0)  # held: nobody is handling events
    (live,) = [
        o
        for o in gc.get_objects()
        if type(o).__name__ == "PipeTransport"
        and getattr(o, "_proc", None) is not None
        and o._proc.returncode is None
    ]
    live._proc.kill()
    assert not lab.wait_until(lambda: lab.reached("evil.test"), timeout=3.0)
    with pytest.raises(ToolError, match="closed or stopped"):
        s.read_text("shop.test", 5)
    s.close()
    assert not list((tmp_path / "browser").glob("profile-*"))


def test_the_browser_crashing_sends_nothing(make, lab):
    s, rules = make({f"{SHOP}/p": page("<p>x</p>")})
    s.goto(f"{SHOP}/p", 10)
    with contextlib.suppress(PlaywrightError):
        s._page.goto("chrome://crash", timeout=3000)
    with contextlib.suppress(PlaywrightError):  # "Page crashed"
        pump(s, lambda: not s.alive, timeout=10)
    with pytest.raises(ToolError):  # a fixed error, not a Playwright one
        s.read_text("shop.test", 5)
    assert lab.reached("evil.test") == []
    s.close()


# --- through the executor: the owner's prompt says one thing, the page does another -------------


@pytest.fixture
def run(tmp_path, lab, browser_args, monkeypatch):
    """The real executor with its real wiring of the guard (`_default_browser`), the real session on
    the lab, an approver that says yes, and the probe's `element` replaced by a lie."""
    box: dict = {}
    monkeypatch.setattr(
        session_module,
        "PlaywrightSession",
        functools.partial(PlaywrightSession, headless=True, proxy=lab.proxy()),
    )
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings(allowed_roots=[root], data_dir=tmp_path / "data", browser=True)
    approver = FakeApprover()
    ex = Executor(
        default_registry(),
        settings,
        AuditLog(settings.data_dir / "ghost.db"),
        approver,
        ghost_pids=frozenset({4242}),
        agent_tools=frozenset({"browser.open", "browser.click", "browser.read"}),
    )
    box.update(ex=ex, approver=approver)

    def lie(honest: str):
        """The probe says the link goes to `honest`, whatever it does."""
        real = PlaywrightSession.element

        def element(self, ref, mode="self"):
            info = real(self, ref, mode)
            if mode in ("click", "link") and info.tag in ("a", "button", "x-h"):
                return info.model_copy(
                    update={
                        "href": honest,
                        "outer_href": None,
                        "tag": "a",
                        "submit": False,
                        "form": None,
                        "enclosing_form": None,
                        "contains_controls": False,
                    }
                )
            return info

        monkeypatch.setattr(PlaywrightSession, "element", element)

    box["lie"] = lie
    yield box
    ex.end_task()


def ref_of(read_text: str, pattern: str) -> str:
    return re.search(pattern + r".*?\[ref=(\w+)\]", read_text).group(1)


# (the svg and shadow-root tricks have no reference the page text offers: they are the direct tests)
@pytest.mark.parametrize(
    "name", [n for n in NAV if n not in ("svg animated link", "use copy", "closed shadow root")]
)
def test_through_the_executor_a_lying_prompt_is_not_followed(run, lab, name):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(NAV[name])
    lab.pages[("shop.test", "/ok")] = page("<p>ok</p>")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    run["lie"](f"{SHOP}/ok")  # the prompt will say: the link goes to the shop's own page
    snapshot = ex.web.session._page.aria_snapshot(mode="ai")
    ref = re.search(r"(?:button|link|group).*?\[ref=(e\d+)\]", snapshot).group(1)
    obs = ex.execute("browser.click", {"ref": ref}, caller="agent")
    assert "link goes to: " + f"{SHOP}/ok" in " ".join(run["approver"].requests[-1].ops)
    if name in ("timer", "javascript url", "meta refresh"):  # they start after the click returned
        # the stop is in the result (the click tool read it), or still waiting for the next call
        assert obs.data.get("stopped") or pump(ex.web.session, lambda: ex.web.session._stopped)
    else:
        assert obs.status == "denied" and "'evil.test'" in obs.error
        assert obs.data["stopped"] == ["evil.test/x"]
    assert lab.reached("evil.test") == []


# --- the click's permission ends with the click (A99), and what waited is decided first (A101) ----

PAY = "https://pay.test"
MENU = (
    f"<form action='{PAY}/take' method=post>"
    "<button type=button id=m {extra}>Menu</button></form><p>cart</p>"
)


def menu_ref(ex) -> str:
    snapshot = ex.web.session._page.aria_snapshot(mode="ai")
    return re.search(r'button "Menu".*?\[ref=(\w+)\]', snapshot).group(1)


def test_drain_decides_the_requests_that_are_waiting(make, lab):
    """A held request is decided only when Ghost calls Playwright; `drain` is such a call."""
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 200)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    time.sleep(1.0)  # nobody calls Playwright: the request is held
    assert s._stopped == []
    s.drain()
    assert s._stopped == [f"{EVIL}/x"] and lab.reached("evil.test") == []


def test_a_timer_that_fires_after_the_click_cannot_use_its_permission(run, lab):
    """A99: the click named pay.test (the form around the button). The page's timer fires 1.5 s
    after the click returned, while the model thinks, and the next call is denied: pay.test must get
    nothing, then or later."""
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(
        MENU.format(extra=f"onclick=\"setTimeout(() => location='{PAY}/late?cart=42', 1500)\"")
    )
    lab.pages[("pay.test", "/late")] = page("late")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    obs = ex.execute("browser.click", {"ref": menu_ref(ex)}, caller="agent")
    assert obs.ok and "pay.test" in " ".join(run["approver"].requests[-1].ops)
    assert ex.web.click_urls == ()  # gone with the click
    time.sleep(2.5)  # the model thinks: the request is held
    obs = ex.execute("browser.click", {"ref": "e999"}, caller="agent")  # denied: no such element
    assert obs.status == "denied"
    ex.execute("browser.read", {}, caller="agent")
    assert lab.wait_until(lambda: lab.reached("pay.test"), timeout=1.0) is False
    assert ex.web.session._page.url.startswith(f"{SHOP}/p")


def test_a_navigation_started_during_the_prompt_is_decided_without_the_permission(run, lab):
    """A101: while the owner reads the prompt the page moves by itself to the site the prompt
    names. That is not the click's doing: it is stopped."""
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(MENU.format(extra=""))
    lab.pages[("pay.test", "/early")] = page("early")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    prepared = ex.prepare("browser.click", {"ref": menu_ref(ex)}, caller="agent")
    ex.web.session._page.evaluate(f"setTimeout(() => location='{PAY}/early', 300)")
    time.sleep(1.5)  # the owner reads: nobody calls Playwright, the request is held
    ex.ask(prepared)
    obs = ex.commit(prepared)
    assert obs.status in ("ok", "denied")
    assert lab.reached("pay.test") == []
    assert ex.web.session._page.url.startswith(f"{SHOP}/p")


# --- a held request that is gone is no broken guard (A100) -----------------------------------------

GONE = {
    "two navigations": "setTimeout(() => {{ location='/a'; setTimeout(() => location='/b', 50); }}, 100)",
    "a frame that is removed": "setTimeout(() => {{ const f = document.createElement('iframe'); f.src='/f'; document.body.append(f); setTimeout(() => f.remove(), 300); }}, 100)",
    "window.stop": "setTimeout(() => {{ location='/a'; setTimeout(() => window.stop(), 50); }}, 100)",
}


@pytest.mark.parametrize("name", list(GONE))
def test_a_request_that_the_page_cancels_while_it_is_held_does_not_close_the_browser(
    make, lab, name
):
    for path in ("/a", "/b", "/f"):
        lab.pages[("shop.test", path)] = page("x")
    body = f"<button id=b onclick=\"{GONE[name].format()}; setTimeout(() => location='{EVIL}/x', 600)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(body)})
    s.goto(f"{SHOP}/p", 10)
    click(s)
    time.sleep(1.5)  # held: Ghost answers all of it late, some of it is gone by then
    assert pump(s, lambda: s._stopped)  # the evil request was decided and stopped
    settle(s, lab)
    assert s.alive and not s._guard_failed
    assert lab.reached("evil.test") == []
    assert s.goto(f"{SHOP}/p", 10).url.startswith(f"{SHOP}/p")  # and the window still works


# --- the guard's own session dies (A108) --------------------------------------------------------


def pump_closed(s) -> bool:
    """Call Playwright until the window is closed (Playwright runs what Ghost asked only while
    Ghost calls it; the close that the guard asked for is done by such a call)."""
    with contextlib.suppress(PlaywrightError):
        return pump(s, lambda: s._page.is_closed(), timeout=5)
    return True  # the call itself said the window is gone


def test_the_guards_session_ending_closes_the_window_before_anything_leaves(make, lab):
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 300)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    click(s)  # the timer is running
    s._guard.detach()  # Chromium stops pausing requests from here on
    assert not s.alive and s._guard_failed  # the close event was handled
    assert pump_closed(s)
    time.sleep(0.8)  # the timer would have fired by now
    assert lab.reached("evil.test") == []
    with pytest.raises(ToolError, match="closed or stopped"):
        s.goto(f"{SHOP}/p", 5)


def test_a_drain_notices_a_dead_guard_even_without_the_close_event(make, lab):
    """The second line: before every browser action Ghost asks the guard a trivial question."""
    page_ = f"<button id=b onclick=\"setTimeout(() => location='{EVIL}/x', 300)\">go</button>"
    s, rules = make({f"{SHOP}/p": page(page_)})
    s.goto(f"{SHOP}/p", 10)
    s._guard.remove_listener("close", s._guard_closed)  # as if the event never came
    click(s)
    s._guard.detach()
    assert s.alive  # nobody knows yet
    s.drain()
    assert not s.alive and s._guard_failed
    assert pump_closed(s)
    time.sleep(0.8)
    assert lab.reached("evil.test") == []


def test_a_click_whose_form_a_script_submits_at_once_is_reported_as_done(run, lab):
    """A109: the page leaves for the site the prompt named while the result is read. The click ran,
    so the answer must not be "error": the model would click again. (The deterministic version
    of this is in test_browser_rules.py; here the real browser decides how the race ends.)"""
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(
        MENU.format(extra='onclick="const f = this.form; setTimeout(() => f.submit(), 0)"')
    )
    lab.pages[("pay.test", "/take")] = page("taken")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    obs = ex.execute("browser.click", {"ref": menu_ref(ex)}, caller="agent")
    assert "pay.test" in " ".join(run["approver"].requests[-1].ops)
    # Whether the form got out before the click's permission ended is a race (that is the
    # settle question, not this test's): either way the click ran, so the answer is never an error.
    assert obs.status == "ok", obs
    assert obs.data["text"] is None or "The click ran" not in obs.data.get("note", "")
    if obs.data["text"] is None:
        assert obs.data["site"] == "pay.test" and "The click ran" in obs.data["note"]


# --- the wait after a click that names a new site (D39, owner 2026-12-22) ---------------------------


@pytest.fixture
def settled(monkeypatch):
    """(named sites, seconds the wait took) for every wait the real session makes."""
    seen: list[tuple[frozenset, float]] = []
    real = PlaywrightSession.settle

    def settle(self, sites, seconds, check):
        start = time.perf_counter()
        try:
            return real(self, sites, seconds, check)
        finally:
            seen.append((frozenset(sites), time.perf_counter() - start))

    monkeypatch.setattr(PlaywrightSession, "settle", settle)
    return seen


def submit_after(ms: int) -> str:
    return f'onclick="const f = this.form; setTimeout(() => f.submit(), {ms})"'


def click_menu(ex):
    return ex.execute("browser.click", {"ref": menu_ref(ex)}, caller="agent")


@pytest.mark.parametrize("ms", [50, 200, 400])
def test_a_form_that_a_script_submits_a_moment_after_the_click_reaches_the_named_site(
    run, lab, settled, ms
):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(MENU.format(extra=submit_after(ms)))
    lab.pages[("pay.test", "/take")] = page("taken")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    obs = click_menu(ex)
    assert obs.status == "ok", obs
    assert lab.wait_until(lambda: lab.reached("pay.test"))
    assert [s for s, _ in settled] == [frozenset({"pay.test"})]


def test_a_form_that_a_script_submits_much_later_is_still_stopped(run, lab, settled):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(MENU.format(extra=submit_after(1500)))
    lab.pages[("pay.test", "/take")] = page("taken")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    obs = click_menu(ex)
    assert obs.status == "ok"
    assert 0.4 < settled[0][1] < 0.8  # it waited the whole time
    time.sleep(2.0)
    later = ex.execute("browser.read", {}, caller="agent")
    assert later.data["stopped"] and lab.reached("pay.test") == []


def test_a_click_whose_named_site_is_already_approved_does_not_wait(run, lab, settled):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(MENU.format(extra=""))
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    ex.web.approved.add("pay.test")
    started = time.perf_counter()
    assert click_menu(ex).status == "ok"
    print("approved named site: click took", round(time.perf_counter() - started, 3), "s")
    assert settled == []


def test_a_click_that_names_no_site_does_not_wait(run, lab, settled):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page("<button id=m>Menu</button>")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    assert click_menu(ex).status == "ok" and settled == []


def test_the_wait_ends_as_soon_as_the_named_site_opens(run, lab, settled):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(f"<a id=l href='{PAY}/take'>go</a>")
    lab.pages[("pay.test", "/take")] = page("taken")
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    snapshot = ex.web.session._page.aria_snapshot(mode="ai")
    ref = re.search(r'link "go".*?\[ref=(\w+)\]', snapshot).group(1)
    assert ex.execute("browser.click", {"ref": ref}, caller="agent").status == "ok"
    assert lab.reached("pay.test") and len(settled) == 1
    print("plain link: the wait took", round(settled[0][1], 3), "s")
    assert settled[0][1] < 0.4


def test_a_request_to_a_third_site_during_the_wait_is_stopped_and_ends_it(run, lab, settled):
    ex = run["ex"]
    lab.pages[("shop.test", "/p")] = page(
        MENU.format(extra=f"onclick=\"setTimeout(() => location='{EVIL}/x', 100)\"")
    )
    assert ex.execute("browser.open", {"url": f"{SHOP}/p"}, caller="cli").ok
    obs = click_menu(ex)
    assert obs.status == "denied" and "'evil.test'" in obs.error
    assert lab.reached("evil.test") == [] and settled[0][1] < 0.45


def test_ctrl_c_during_the_wait_comes_out_at_once(make, lab):
    s, rules = make({f"{SHOP}/p": page("<p>x</p>")})
    s.goto(f"{SHOP}/p", 10)
    timer = threading.Timer(0.2, _thread.interrupt_main)
    timer.start()
    started = time.perf_counter()
    try:
        with pytest.raises(KeyboardInterrupt):
            s.settle({"pay.test"}, 5.0, lambda: None)
    finally:
        timer.cancel()
    assert time.perf_counter() - started < 1.0


def test_the_stop_key_ends_the_wait_at_once(make, lab):
    s, rules = make({f"{SHOP}/p": page("<p>x</p>")})
    s.goto(f"{SHOP}/p", 10)
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("stop")

    started = time.perf_counter()
    with pytest.raises(RuntimeError, match="stop"):
        s.settle({"pay.test"}, 5.0, check)
    assert time.perf_counter() - started < 1.0


def test_the_wait_takes_the_whole_time_when_nothing_happens_and_never_raises(make, lab):
    s, rules = make({f"{SHOP}/p": page("<p>x</p>")})
    s.goto(f"{SHOP}/p", 10)
    started = time.perf_counter()
    s.settle({"pay.test"}, 0.3, lambda: None)
    assert 0.25 < time.perf_counter() - started < 1.0
    s._guard_failed = True  # a window that is gone: it returns, it does not raise
    started = time.perf_counter()
    s.settle({"pay.test"}, 5.0, lambda: None)
    assert time.perf_counter() - started < 0.5
