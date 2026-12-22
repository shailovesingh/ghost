"""The real Chromium, headless, on pages the tests make themselves (`pytest -m browser`).

Nothing here reaches a real site: test pages are answered by Playwright's `route.fulfill`
(`test_pages`), and every other request goes to Ghost's own filter proxy, whose resolver and
connector are fakes, so the tests can see exactly what Chromium asked for. The whole file is
skipped if Chromium is not installed."""

import contextlib
import json
import re
import socket
import threading
import time
from pathlib import Path

import pytest

from ghost.security.browser import Address, live_address
from ghost.tools.base import ToolError
from ghost.tools.browser.proxy import FilterProxy

pytestmark = pytest.mark.browser

pytest.importorskip("playwright")
from ghost.tools.browser.session import PlaywrightSession  # noqa: E402

SHOP = "https://shop.test/"
PAGES = {
    SHOP: """<title>Shop</title><h1>Hello shop</h1><a href='/next?x=1'>Next page</a>
<a href='mailto:a@b.c'>Mail us</a><a href='ms-settings:network'>Settings</a>
<form action='https://shop.test/buy' method=post>
<label>Name <input name=n></label>
<label>Secret <input type=password name=p value=hunter2></label>
<select name=s><option>a<option>b</select>
<input type=hidden name=h value=zz><button>Order now</button></form>
<iframe src='https://ads.test/frame' title=ad></iframe>
<iframe src='https://shop.test/inner'></iframe>""",
    "https://ads.test/frame": "<h2>ADVERT TEXT from another host</h2><input name=adin>",
    "https://shop.test/inner": "<p>inner same host</p>",
    "https://shop.test/next?x=1": "<title>Next</title><p>second page</p>",
    "https://shop.test/popup": "<button onclick=\"window.open('https://shop.test/next?x=1')\">Pop</button>"
    "<button onclick=\"alert('hi')\">Alert</button>"
    "<a href='/file.bin' download>Download</a>"
    "<a href='https://shop.test/blank' target=_blank>New tab</a>",
    "https://shop.test/file.bin": (
        200,
        {"content-type": "application/octet-stream", "content-disposition": "attachment"},
        "bytes",
    ),
    "https://shop.test/blank": "<p>opened in a new tab</p>",
    "https://shop.test/hop": "<script>location.href='https://other.test/landing'</script>",
    "https://other.test/landing": "<p>OTHER SITE TEXT</p>",
    # a page that tries to lie about its own password field
    "https://shop.test/forge": """<input type=password id=p value=topsecret>
<script>
Object.defineProperty(HTMLInputElement.prototype, 'type', {get() { return 'text'; }});
Object.defineProperty(Element.prototype, 'getAttribute', {value() { return 'text'; }});
Object.defineProperty(HTMLInputElement.prototype, 'autocomplete', {get() { return ''; }});
</script>""",
}


class Net:
    """Fake name lookups and connections, recording what the browser asked the proxy for."""

    def __init__(self, answers: dict[str, list[str]] | None = None) -> None:
        self.answers = answers or {}
        self.resolved: list[str] = []
        self.connected: list[tuple[str, int]] = []

    def resolver(self, host: str) -> list[str]:
        self.resolved.append(host)
        return self.answers.get(host, [])

    def connector(self, address: str, port: int, timeout: float) -> socket.socket:
        self.connected.append((address, port))
        raise OSError("no real connections in tests")


@pytest.fixture
def make(tmp_path, loopback):
    sessions = []

    def build(pages=PAGES, net=None, allow=None):
        """`allow`: what the guard lets the window request. Default: every site that the test
        pages name (the guard itself is tested in test_browser_guard.py)."""
        net = net or Net()
        proxy = FilterProxy(resolver=net.resolver, connector=net.connector)
        if allow is None:
            hosts = {m for u in pages for m in re.findall(r"https://([a-z0-9.-]+)", u)}
            hosts |= {
                m for p in pages.values() for m in re.findall(r"https://([a-z0-9.-]+)", str(p))
            }
            allow = lambda url: (live_address(url) or Address("", "")).host in hosts  # noqa: E731
        s = PlaywrightSession(
            tmp_path / "browser", allow=allow, headless=True, test_pages=pages, proxy=proxy
        )
        sessions.append(s)
        return s, net, proxy

    yield build
    for s in sessions:
        s.close()


def _ref(text: str, pattern: str) -> str:
    return re.search(pattern + r".*?\[ref=(\w+)\]", text).group(1)


def test_reads_the_page_and_the_elements_with_the_facts_the_policy_needs(make):
    s, _, _ = make()
    assert s.goto(SHOP, 10).status == 200
    c = s.read_text("shop.test", 10)
    assert c.title == "Shop" and "Hello shop" in c.text
    link = s.element(_ref(c.text, r'link "Next page"'), "link")
    assert link.href == "https://shop.test/next?x=1"
    button = s.element(_ref(c.text, r'button "Order now"'), "click")
    assert button.submit and button.form.action == "https://shop.test/buy"
    by_name = {f.name: f for f in button.form.fields}
    assert by_name["p"].secret and by_name["p"].value == "" and by_name["p"].length == 7
    assert by_name["n"].type == "text"


def test_a_password_value_never_appears_in_the_page_text(make):
    s, _, _ = make()
    s.goto(SHOP, 10)
    text = s.read_text("shop.test", 10).text
    assert "hunter2" not in text and "(value not shown)" in text


def test_a_page_cannot_lie_about_its_password_field_by_patching_the_dom(make):
    s, _, _ = make()
    s.goto("https://shop.test/forge", 10)
    c = s.read_text("shop.test", 10)
    assert "topsecret" not in c.text
    ref = re.search(r"\[ref=(\w+)\]", c.text).group(1)
    assert s.element(ref).secret


def test_text_of_another_sites_frame_is_not_returned(make):
    s, _, _ = make()
    s.goto(SHOP, 10)
    text = s.read_text("shop.test", 10).text
    assert "ADVERT TEXT" not in text and "content from another site" in text
    assert "inner same host" in text


def test_the_page_that_moved_to_another_site_is_not_read(make):
    s, _, _ = make()
    s.goto("https://shop.test/hop", 10)
    with pytest.raises(ToolError, match="not on the site"):
        s.read_text("shop.test", 10)


def test_fill_and_click_a_link_work_and_stay_in_one_tab(make):
    s, _, _ = make()
    s.goto(SHOP, 10)
    text = s.read_text("shop.test", 10).text
    name = _ref(text, r'textbox "Name"')
    s.fill(name, "Ann", 5)
    assert s.element(name).value == "Ann"
    s.click(_ref(text, r'link "Next page"'), 5)
    assert s.state().url == "https://shop.test/next?x=1"


def test_popups_new_tabs_dialogs_and_downloads_do_nothing(make):
    s, _, _ = make()
    s.goto("https://shop.test/popup", 10)
    text = s.read_text("shop.test", 10).text
    for name in ("Pop", "Alert", "Download", "New tab"):
        s.click(_ref(text, rf'(?:button|link) "{name}"'), 5)
        assert len(s._ctx.pages) == 1, name
    assert s.alive and s.state().url.startswith("https://shop.test/")


@pytest.mark.parametrize("name", ["Mail us", "Settings"])
def test_a_link_to_another_program_is_seen_as_such_by_the_probe(make, name):
    s, _, _ = make()
    s.goto(SHOP, 10)
    text = s.read_text("shop.test", 10).text
    href = s.element(_ref(text, rf'link "{name}"'), "link").href
    assert href.startswith(("mailto:", "ms-settings:"))  # the policy refuses to click these


def test_chromium_names_go_to_the_proxy_and_a_local_name_is_refused(make):
    net = Net(
        {
            "public.test": ["93.184.216.34"],
            "evil.test": ["127.0.0.1"],
            "mixed.test": ["8.8.8.8", "10.0.0.5"],
        }
    )
    s, net, proxy = make(net=net, allow=lambda url: True)
    for host in ("public.test", "evil.test", "mixed.test", "nothere.test"):
        with pytest.raises(ToolError):
            s.goto(f"https://{host}/", 5)
    assert set(net.resolved) >= {"public.test", "evil.test", "mixed.test", "nothere.test"}
    assert net.connected == [("93.184.216.34", 443)]  # only the public name got a connection
    assert len(proxy.refusals) >= 3


def test_nothing_reaches_a_local_server_over_http_or_by_ip(make):
    hits = []
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    port = server.getsockname()[1]

    def accept():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            hits.append(1)
            conn.close()

    threading.Thread(target=accept, daemon=True).start()
    s, _, _ = make()
    try:
        for url in (
            f"http://localhost:{port}/",
            f"http://127.0.0.1:{port}/",
            f"https://127.0.0.1:{port}/",
        ):
            # an error, or the proxy's own refusal page: either way nothing reached the server
            with contextlib.suppress(ToolError):
                s.goto(url, 5)
    finally:
        server.close()
    assert hits == []


def test_chromium_is_started_with_every_protection(make, monkeypatch):
    """The settings that can't be seen from a page: the sandbox, the flags that keep QUIC, WebRTC
    and local name lookups from going around the proxy, the profile's mail handler."""
    from playwright.sync_api._generated import BrowserType

    seen = {}
    real = BrowserType.launch_persistent_context

    def spy(self, user_data_dir, *a, **kw):
        seen.update(kw)
        seen["prefs"] = json.loads((Path(user_data_dir) / "Default" / "Preferences").read_text())
        return real(self, user_data_dir, *a, **kw)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", spy)
    make()
    assert seen["chromium_sandbox"] is True
    assert "--no-sandbox" not in seen["args"]
    assert "--disable-popup-blocking" in seen["ignore_default_args"]
    assert seen["service_workers"] == "block"
    assert seen["accept_downloads"] is False
    assert seen["permissions"] == []
    assert seen["proxy"]["server"].startswith("http://127.0.0.1:")
    for flag in (
        "--disable-quic",
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--deny-permission-prompts",
    ):
        assert flag in seen["args"], flag
    # A47: written before Chromium starts, so that `mailto:` goes to a web address we refuse
    (handler,) = seen["prefs"]["custom_handlers"]["registered_protocol_handlers"]
    assert handler["protocol"] == "mailto" and handler["url"].startswith("https://blocked.invalid/")
    assert handler["default"] is True


def test_no_service_worker_no_download_and_no_permission_reaches_the_page(make):
    pages = PAGES | {
        "https://shop.test/sw.js": (200, {"content-type": "text/javascript"}, "// worker"),
    }
    s, _, _ = make(pages=pages)
    s.goto("https://shop.test/popup", 10)
    downloads = []
    s._page.on("download", downloads.append)
    s._page.get_by_text("Download").click()
    s._page.wait_for_timeout(1000)
    assert len(downloads) == 1 and "accept_downloads" in downloads[0].failure()  # refused
    registered = s._page.evaluate(
        "navigator.serviceWorker.register('/sw.js').then(() => 0, () => 0)"
        ".then(() => new Promise(r => setTimeout(r, 1500)))"
        ".then(() => navigator.serviceWorker.getRegistrations()).then(r => r.length)"
    )
    assert registered == 0
    denied = s._page.evaluate(
        "new Promise(r => navigator.geolocation.getCurrentPosition(() => r('granted'),"
        " e => r('denied ' + e.code), {timeout: 3000}))"
    )
    assert denied == "denied 1"


def test_the_profile_is_deleted_after_close_after_a_failure_and_when_closed_twice(make, tmp_path):
    s, _, _ = make()
    with pytest.raises(ToolError):
        s.goto("https://nothere.test/", 5)
    assert list((tmp_path / "browser").glob("profile-*"))
    s.close()
    s.close()
    assert not list((tmp_path / "browser").glob("profile-*"))


def test_the_window_closing_under_us_is_a_fixed_error_not_a_crash(make):
    s, _, _ = make()
    s.goto(SHOP, 10)
    with contextlib.suppress(Exception):
        s._ctx.close()
    with pytest.raises(ToolError, match="closed or stopped"):
        s.goto(SHOP, 5)
    assert not s.alive
    s.close()  # still fine


def test_the_driver_dying_is_a_fixed_error_and_close_still_works(make, tmp_path):
    s, _, _ = make()
    s.goto(SHOP, 10)
    # what Ctrl+C does to the node driver (found through gc: Playwright keeps it private)
    import gc

    live = [
        o
        for o in gc.get_objects()
        if type(o).__name__ == "PipeTransport" and getattr(o, "_proc", None) is not None
        if o._proc.returncode is None
    ]
    assert len(live) == 1  # this test's driver
    live[0]._proc.kill()
    with pytest.raises(ToolError, match="closed or stopped"):
        s.read_text("shop.test", 5)
    assert not s.alive
    s.close()
    assert not list((tmp_path / "browser").glob("profile-*"))


def test_a_page_that_moves_to_another_site_while_it_is_read_leaks_nothing(make):
    s, _, _ = make()
    s.goto(SHOP, 10)
    real = s._drop_foreign_frames

    def moves_then_filters(snapshot, key):
        s._page.goto("https://other.test/landing")  # the page moved after the check
        return real(snapshot, key)

    s._drop_foreign_frames = moves_then_filters
    with pytest.raises(ToolError) as e:
        s.read_text("shop.test", 10)
    assert "OTHER SITE TEXT" not in str(e.value)


def test_a_page_that_navigates_during_the_snapshot_is_read_again(make):
    """A45: the text of the page that was left is not returned; the read starts again."""
    s, _, _ = make()
    s.goto(SHOP, 10)
    real = s._drop_foreign_frames
    moves = []

    def moves_then_filters(snapshot, key):
        if not moves:
            moves.append(1)
            s._page.goto("https://shop.test/next?x=1")  # the same site, another page
        return real(snapshot, key)

    s._drop_foreign_frames = moves_then_filters
    text = s.read_text("shop.test", 10).text
    assert "second page" in text and "Hello shop" not in text and moves


def test_a_slow_image_does_not_make_a_readable_page_a_failure(make):
    """A50: the page text is there; one image that never arrives must not fail the open."""
    page = "<title>Slow</title><p>readable text</p><img src='https://slow.test/i.png'>"
    s, _, _ = make(pages={"https://news.test/": page})
    s._ctx.route("https://slow.test/**", lambda route: None)  # never answered
    start = time.monotonic()
    state = s.goto("https://news.test/", 20)
    assert state.status == 200 and time.monotonic() - start < 15
    assert "readable text" in s.read_text("news.test", 10).text


# --- A43: a password never reaches the page text -----------------------------------------------

SECRETS = (
    "<input type=password aria-label=Pw placeholder='Your password' value=hunter2>"
    "<input aria-label=Card autocomplete=cc-number placeholder='Card number'"
    " value=4111222233334444>"
    "<input type=password aria-label='Pw [ref=e9] x' value=sneaky1>"
    "<input aria-label=Name placeholder='Your name' value=Ann>"
    "<input type=password aria-label=Short value=ab>"
    "<input aria-label=Code autocomplete=one-time-code value=987654>"
)


def test_secret_values_are_not_in_the_text_with_or_without_a_placeholder(make):
    s, _, _ = make(pages={SHOP: "<title>t</title>" + SECRETS})
    s.goto(SHOP, 10)
    text = s.read_text("shop.test", 10).text
    for secret in ("hunter2", "4111222233334444", "sneaky1", "987654"):
        assert secret not in text, secret
    assert "Your password" not in text and "Card number" not in text  # nested lines go too
    assert "Your name" in text and ": Ann" not in text.replace("text: Ann", "")  # ordinary stays
    assert "text: Ann" in text
    assert text.count("(value not shown)") == 5  # four secrets with ref, plus the short one


def test_a_secret_that_the_text_layout_does_not_reveal_is_caught_by_the_net(make):
    """A password box with another role shows its value on a line Ghost does not rewrite. The check
    against the live values refuses the whole read, and the message does not repeat the value."""
    page = "<title>t</title><input type=password role=button aria-label=Odd value=oddsecret>"
    s, _, _ = make(pages={SHOP: page})
    s.goto(SHOP, 10)
    with pytest.raises(ToolError, match="would have been in the page text") as e:
        s.read_text("shop.test", 10)
    assert "oddsecret" not in str(e.value)


def test_a_short_secret_in_an_odd_layout_is_caught_but_does_not_block_ordinary_pages(make):
    odd = "<title>t</title><input type=password role=button aria-label=Odd value=ab>"
    ordinary = "<title>t</title><p>abacus about ab</p><input type=password aria-label=P value=ab>"
    s, _, _ = make(pages={SHOP: odd, "https://shop.test/o": ordinary})
    s.goto(SHOP, 10)
    with pytest.raises(ToolError, match="would have been in the page text"):
        s.read_text("shop.test", 10)
    s.goto("https://shop.test/o", 10)
    assert "abacus about ab" in s.read_text("shop.test", 10).text


def test_a_password_with_invisible_characters_is_still_caught_when_playwright_drops_them(make):
    """A60: a field the page gave `role=link` shows its value on a line Ghost does not rewrite;
    Playwright drops a zero-width space and a soft hyphen from it."""
    page = (
        "<title>t</title><input type=password role=link aria-label=Odd value='zq4\u200bab\u00adcd'>"
    )
    s, _, _ = make(pages={SHOP: page})
    s.goto(SHOP, 10)
    assert "zq4abcd" in s._page.aria_snapshot(mode="ai")  # the characters are gone in the text
    with pytest.raises(ToolError, match="would have been in the page text"):
        s.read_text("shop.test", 10)


def test_a_failed_check_for_passwords_refuses_the_read(make, monkeypatch):
    from ghost.tools.browser import session as module

    s, _, _ = make()
    s.goto(SHOP, 10)
    monkeypatch.setattr(module, "_ENGINE", "noSuchEngine")  # the question goes to nobody
    with pytest.raises(ToolError):
        s.read_text("shop.test", 10)


# --- A48: a second Ctrl+C while closing --------------------------------------------------------


def test_an_interrupt_while_closing_still_closes_everything_and_deletes_the_profile(make, tmp_path):
    s, _, proxy = make()
    s.goto(SHOP, 10)
    real_close = s._ctx.close

    def close_then_interrupt():
        real_close()
        raise KeyboardInterrupt

    s._ctx.close = close_then_interrupt
    with pytest.raises(KeyboardInterrupt):
        s.close()  # the interrupt comes out again, after the other steps
    assert not list((tmp_path / "browser").glob("profile-*"))  # the profile was deleted
    assert proxy._server is None  # and the proxy stopped
    s.close()  # and a second call is harmless
