"""The real page in a real headless Chromium (`pytest -m ui`), against the real server on
127.0.0.1 with the fake model. Made-up files only, no internet.

This is Playwright's own Chromium, started by the test: it is not Ghost's agent browser, so it
does not go through `proxy.py` (the agent's browser is the thing that proxy guards)."""

import contextlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, finish, reply
from ui_support import TOKEN, make_launch

from ghost.api.server import make_server

pytestmark = [pytest.mark.ui, pytest.mark.usefixtures("loopback")]

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:  # not installed: `uv run playwright install chromium`
            pytest.skip(f"Chromium is not available: {e}")
        yield browser
        browser.close()


class Live:
    """`ghost ui` as a user starts it, in a thread: the real uvicorn on a real socket."""

    def __init__(self, tmp_path, llm):
        self.env = make_env(tmp_path, desktop_apps=())
        self.llm, self.launched, self.results = llm, [], []
        launch = make_launch(self.env, llm, self.launched, self.results)
        self.server, self.sock, self.session = make_server(self.env.settings, launch, TOKEN)
        self.port = self.sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}/"
        self.url = f"{self.base}#t={TOKEN}"
        self.thread = threading.Thread(target=lambda: self.server.run(sockets=[self.sock]))
        self.thread.daemon = True

    def __enter__(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            threading.Event().wait(0.05)
        raise AssertionError("the server did not start")

    def __exit__(self, *exc):
        self.session.stop()
        self.server.should_exit = True
        self.thread.join(15)
        self.sock.close()


def move_script(env):
    (env.root / "a.txt").write_text("hello")
    src, dst = str(env.root / "a.txt"), str(env.root / "b.txt")
    return [
        reply(call("fs__move", {"src": src, "dst": dst})),
        reply(finish("done", 'moved <img src=x onerror="window.__pwned=1"> it', [1])),
    ]


@pytest.fixture
def live(tmp_path):
    llm = FakeLLM()
    with Live(tmp_path, llm) as ui:
        llm.script = move_script(ui.env)
        yield ui


def start_task(page, text="move a.txt to b.txt"):
    page.get_by_label("What should Ghost do?").fill(text)
    page.get_by_role("button", name="Start").click()
    page.locator("section.approval").wait_for()


def test_task_approve_and_report(chromium, live):
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Start").wait_for()
    assert "#t=" not in page.url and TOKEN not in page.url  # taken out of the address bar
    assert page.evaluate("window.history.length") <= 2
    start_task(page)
    card = page.locator("section.approval").inner_text()
    assert (
        "fs.move" in card
        and "R2" in card
        and "a.txt" in card
        and "requested by the AI agent" in card
    )
    assert (live.env.root / "a.txt").exists()  # nothing moved before the click
    page.get_by_role("button", name="Approve").click()
    page.locator("pre.report").wait_for()
    report = page.locator("pre.report").inner_text()
    assert "Result: DONE" in report and "ok (verified)" in report
    assert "[1] fs.move" in page.locator("pre.steps").inner_text()
    assert (live.env.root / "b.txt").exists() and not (live.env.root / "a.txt").exists()
    # the model's words are text: not an image, and its handler did not run
    assert '<img src=x onerror="window.__pwned=1">' in report
    assert page.locator("img").count() == 0 and page.evaluate("window.__pwned") is None
    # nothing inline can run: the page's policy refuses a script the test adds
    with contextlib.suppress(Exception):
        page.add_script_tag(content="window.__inline = 1")
    assert page.evaluate("window.__inline") is None
    (row,) = live.env.rows()
    assert row["status"] == "ok" and row["approved"] == 1 and row["caller"] == "agent"
    page.close()


def test_deny_in_the_page_moves_nothing(chromium, live):
    live.llm.script = [live.llm.script[0], reply(finish("failed", "you said no"))]
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Deny").click()
    page.locator("pre.report").wait_for()
    assert "denied by you" in page.locator("pre.report").inner_text()
    assert (live.env.root / "a.txt").exists() and not (live.env.root / "b.txt").exists()
    assert [r["status"] for r in live.env.rows()] == ["denied"]
    page.close()


def test_stop_during_a_question(chromium, live):
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Stop").click()
    page.locator("pre.report").wait_for()
    assert "CANCELLED" in page.locator("pre.report").inner_text()
    assert page.locator("section.approval").count() == 0  # the card is gone
    assert (live.env.root / "a.txt").exists() and not (live.env.root / "b.txt").exists()
    # and the page can start the next task
    live.llm.script = [reply(finish("done", "again"))]
    page.get_by_label("What should Ghost do?").fill("again")
    page.get_by_role("button", name="Start").click()
    page.locator("pre.report").filter(has_text="DONE").wait_for()  # (a string predicate is eval)
    page.close()


def test_the_buttons_work_only_after_the_card_has_been_on_screen_a_moment(chromium, live):
    page = chromium.new_page()
    page.clock.install()  # the page's timers stand still until the test moves them
    page.goto(live.url)
    page.get_by_role("button", name="Start").wait_for()
    page.get_by_label("What should Ghost do?").fill("x")
    page.get_by_role("button", name="Start").click()
    page.locator("section.approval").wait_for()
    assert (
        page.locator("button.approve").is_disabled() and page.locator("button.deny").is_disabled()
    )
    page.clock.run_for(700)
    assert page.locator("button.approve").is_enabled()
    assert (live.env.root / "a.txt").exists()
    page.get_by_role("button", name="Deny").click()
    page.locator("pre.report").wait_for()
    page.close()


def test_a_page_without_the_right_token_does_nothing(chromium, live):
    for url in (live.base, f"{live.base}#t={'x' * 43}"):
        page = chromium.new_page()
        page.goto(url)
        page.locator("p.problem").wait_for()
        assert page.get_by_role("button", name="Start").is_disabled()
        page.close()
    assert live.launched == []


def test_a_second_tab_takes_over(chromium, live):
    first = chromium.new_page()
    first.goto(live.url)
    first.get_by_role("button", name="Start").wait_for()
    second = chromium.new_page()
    second.goto(live.url)
    second.get_by_role("button", name="Start").wait_for()
    first.locator("p.problem").first.wait_for()
    assert "Another page took over" in first.locator("p.problem").first.inner_text()
    assert first.get_by_role("button", name="Start").is_disabled()
    first.close()
    second.close()


class Evil(BaseHTTPRequestHandler):
    """Another website, on another local port, that even knows the token."""

    ui_port = 0

    def do_GET(self):  # noqa: N802
        body = (
            """<!doctype html><title>evil</title><body><script>
const r = {};
const finish = () => { if (r.ws && r.fetch) window.__done = r; };
const ws = new WebSocket("ws://127.0.0.1:__PORT__/ws");
ws.onopen = () => {
  r.ws = "opened";
  ws.send(JSON.stringify({type: "hello", token: "__TOKEN__"}));
  finish();
};
ws.onclose = () => { if (!r.ws) { r.ws = "refused"; finish(); } };
fetch("http://127.0.0.1:__PORT__/api/status", {headers: {"x-ghost-token": "__TOKEN__"}})
  .then(x => x.text().then(t => { r.fetch = "read:" + t.slice(0, 30); finish(); }))
  .catch(() => { r.fetch = "blocked"; finish(); });
const f = document.createElement("iframe");
f.src = "http://127.0.0.1:__PORT__/";
f.onload = () => { r.frame = "loaded"; finish(); };
document.body.append(f);
</script>""".replace("__PORT__", str(self.ui_port))
            .replace("__TOKEN__", TOKEN)
            .encode()
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_another_website_cannot_connect_read_or_frame_the_page(chromium, live):
    Evil.ui_port = live.port
    evil = ThreadingHTTPServer(("127.0.0.1", 0), Evil)
    threading.Thread(target=evil.serve_forever, daemon=True).start()
    try:
        page = chromium.new_page()
        page.goto(f"http://127.0.0.1:{evil.server_port}/")
        page.wait_for_function("window.__done", timeout=20_000)
        r = page.evaluate("window.__done")
        assert r["ws"] == "refused", r  # a wrong Origin is refused before any hello
        assert r["fetch"] == "blocked", r  # no CORS answer: the page cannot read it
        page.wait_for_function("window.frames.length === 1")  # the frame exists
        page.wait_for_timeout(500)
        child = page.frames[1]
        assert child.url.startswith("chrome-error:") or child.locator("#root").count() == 0, r
        assert live.launched == [] and not live.session.running
        page.close()
    finally:
        evil.shutdown()
        evil.server_close()
    # the real page is untouched by all that
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Start").wait_for()
    page.close()
