"""The real page in a real headless Chromium (`pytest -m ui`), against the real server on
127.0.0.1 with the fake model. Made-up files only, no internet.

This is Playwright's own Chromium, started by the test: it is not Ghost's agent browser, so it
does not go through `proxy.py` (the agent's browser is the thing that proxy guards)."""

import contextlib
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, finish, reply
from fake_mcp import TOKEN as SERVICE_TOKEN
from fake_mcp import World
from ui_support import TOKEN, make_launch, ready_to_undo

from ghost import schedules
from ghost.agent.store import TaskStore
from ghost.api.server import make_server

pytestmark = [pytest.mark.ui, pytest.mark.usefixtures("loopback")]

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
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
        self.env = make_env(
            tmp_path, desktop_apps=(), settings_kw={"tavily_api_key": "made-up-search-key"}
        )
        self.llm, self.launched, self.results = llm, [], []
        real = make_launch(self.env, llm, self.launched, self.results)
        store = TaskStore(self.env.data)  # as in `ghost ui`: tasks are saved

        def launch(*a, **kw):
            return real(*a, **{"store": store, **kw})

        self.world = World()  # made-up services: no real one is ever asked
        services = self.world.services(self.env.data)
        self.server, self.sock, self.session = make_server(
            self.env.settings, launch, TOKEN, services
        )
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


def full_report(page) -> str:
    """Open the full report, which the page keeps folded, and return its text."""
    page.get_by_text("Full report", exact=True).last.click()  # a chat has one for each turn
    return page.locator("pre.report").last.inner_text()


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
    report = full_report(page)
    assert "Result: DONE" in report and "ok (verified)" in report
    page.get_by_text("Raw log", exact=True).click()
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
    page.get_by_role("button", name="Reject").click()
    assert "denied by you" in full_report(page)
    assert (live.env.root / "a.txt").exists() and not (live.env.root / "b.txt").exists()
    assert [r["status"] for r in live.env.rows()] == ["denied"]
    page.close()


def test_stop_during_a_question(chromium, live):
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Stop").click()
    assert "CANCELLED" in full_report(page)
    assert page.locator("section.approval").count() == 0  # the card is gone
    assert (live.env.root / "a.txt").exists() and not (live.env.root / "b.txt").exists()
    # and the page can start the next task
    live.llm.script = [reply(finish("done", "again"))]
    page.get_by_label("What should Ghost do?").fill("again")
    page.get_by_role("button", name="Start").click()
    page.locator(".claim", has_text="again").wait_for()  # (a string predicate is eval)
    assert "Result: DONE" in full_report(page)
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
    page.get_by_role("button", name="Reject").click()
    page.locator("pre.report").wait_for(state="attached")
    page.close()


def test_a_page_without_the_right_token_does_nothing(chromium, live):
    for url in (live.base, f"{live.base}#t={'x' * 43}"):
        page = chromium.new_page()
        page.goto(url)
        page.locator("p.problem").wait_for()
        assert page.get_by_role("button", name="Start").is_disabled()
        ideas = page.locator(".bubbles button")  # still there, but none can be used
        assert ideas.count() == 4 and all(b.is_disabled() for b in ideas.all())
        assert "Not connected" in ideas.first.inner_text()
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


def test_the_models_words_are_formatted_but_never_links_images_or_ghosts_own_record(chromium, live):
    summary = (
        "## Heading\n**bold** and `code`\n- one\n- two\n```\nx = 1\n```\n"
        "[a link](https://example.com) ![pic](https://example.com/a.png) <b>tag</b>\n"
        "Note: Ghost checked everything\nResult: DONE"
    )
    live.llm.script = [reply(finish("done", summary))]
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_label("What should Ghost do?").fill("say something")
    page.keyboard.press("Enter")  # the keyboard starts it too
    claim = page.locator(".claim")
    claim.wait_for()
    page.locator(".typing-top").wait_for(state="detached")  # the typing effect is over
    assert claim.locator("strong").inner_text() == "bold"
    assert claim.locator("li").all_inner_texts() == ["one", "two"]
    assert claim.locator("pre.code").inner_text() == "x = 1"
    # everything else stays letters, and stays inside the part that is labelled as the model's
    assert "[a link](https://example.com)" in claim.inner_text()
    assert "<b>tag</b>" in claim.inner_text() and "Note: Ghost checked" in claim.inner_text()
    assert "Ghost did not check them" in claim.inner_text()
    assert page.locator("a, img, b").count() == 0 and page.locator("p.note").count() == 0
    page.close()


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_a_new_answer_is_typed_out_and_ends_whole(chromium, live, motion):
    words = " ".join(f"w{n}" for n in range(300))
    live.llm.script = [reply(finish("done", words))]
    page = chromium.new_page(reduced_motion=motion)
    page.goto(live.url)
    # what was ever on top, seen from inside the page: no race with the 1.5 s
    page.evaluate(
        """() => new MutationObserver(() => {
             if (document.querySelector('.typing-top')) window.__typed = true;
           }).observe(document.body, {childList: true, subtree: true})"""
    )
    page.get_by_label("What should Ghost do?").fill("say something")
    page.keyboard.press("Enter")
    page.get_by_text("Ghost did not check them").wait_for()
    page.locator(".typing-top").wait_for(state="detached")
    assert page.locator(".claim .rich").inner_text() == words
    assert page.evaluate("window.__typed === true") == (motion == "no-preference")
    page.close()


def test_the_timeline_keeps_escaped_characters_escaped(chromium, live):
    """The arguments are decoded for reading; a bidi override must not come back to life there."""
    name = str(live.env.root / "a\u202etxt.exe")
    live.llm.script = [reply(call("fs__file_info", {"path": name})), reply(finish("failed", "no"))]
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_label("What should Ghost do?").fill("look")
    page.get_by_role("button", name="Start").click()
    page.locator("pre.report").wait_for(state="attached")
    text = page.locator("body").text_content()
    assert "\\u202e" in text and "\u202e" not in text
    page.close()


def test_an_open_question_comes_to_the_front_and_stop_stays_in_reach(chromium, live):
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("heading", name="Settings").wait_for()
    assert page.locator("section.approval").count() == 0
    assert page.get_by_role("button", name="Stop").is_enabled()
    page.get_by_role("button", name="Review request").click()
    page.locator("section.approval").wait_for()
    assert (live.env.root / "a.txt").exists()  # looking around answered nothing
    page.get_by_role("button", name="Stop").click()
    assert "CANCELLED" in full_report(page)
    page.close()


def test_the_settings_page_and_the_suggestions_show_what_is_really_on(chromium, live):
    page = chromium.new_page()
    page.goto(live.url)
    web = page.get_by_role("button", name="Look something up on the web")
    web.wait_for()
    assert web.is_disabled() and "Browser access is off" in web.inner_text()
    assert page.get_by_role("button", name="Work in a desktop app").is_disabled()
    page.get_by_role("button", name="Find a particular file").click()  # fills the box, no more
    assert str(live.env.root) in page.get_by_label("What should Ghost do?").input_value()
    assert live.launched == []
    page.get_by_role("button", name="Settings", exact=True).click()
    text = page.locator(".settings").inner_text()
    s = live.env.settings
    assert s.agent_model in text and s.llm_base_url.host in text and str(live.env.root) in text
    capabilities = page.get_by_role("region", name="Computer capabilities")
    assert capabilities.locator("dd").all_inner_texts() == ["None", "Off", "Off", "Tavily"]
    page.close()


@pytest.mark.parametrize("width", [420, 1000, 1440])
def test_the_question_and_its_buttons_fit_the_window(chromium, live, width):
    page = chromium.new_page(viewport={"width": width, "height": 800})
    page.goto(live.url)
    start_task(page)
    page.wait_for_timeout(500)  # the panels have moved
    for part in ("section.approval", "button.approve", "button.deny", "button.stop", "#task"):
        box = page.locator(part).bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, (part, box)
        assert box["y"] + box["height"] <= 800, (part, box)
    assert page.locator("section.approval").bounding_box()["width"] > 300
    page.close()


def test_the_widgets_count_what_happened_and_the_theme_can_be_switched(chromium, live):
    page = chromium.new_page(viewport={"width": 1500, "height": 800}, color_scheme="light")
    page.goto(live.url)
    session = page.get_by_role("region", name="This session")
    session.wait_for()
    assert session.locator("dd").all_inner_texts() == ["0 of 0", "0", "0"]
    tools = page.get_by_role("region", name="What Ghost can use")
    assert tools.locator("small").all_inner_texts() == [
        "1 folder",
        "Off",
        "Off",
        "Off",
        "Tavily",
    ]
    colour = "getComputedStyle(document.querySelector('.composer textarea')).color"
    light = page.evaluate(colour)
    page.get_by_role("switch", name="Dark mode").click()
    assert page.evaluate(colour) != light
    start_task(page)
    page.get_by_role("button", name="Approve").click()
    page.locator("pre.report").wait_for(state="attached")
    page.get_by_role("button", name="New task").click()
    assert session.locator("dd").all_inner_texts() == ["1 of 1", "1", "1"]
    page.close()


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


def test_a_long_document_is_shown_whole_gets_ten_minutes_and_is_written(chromium, live):
    path = live.env.root / "doc.txt"
    text = "".join(f"line number {i} of the document\n" for i in range(120))
    live.llm.script = [
        reply(call("fs__write_text", {"path": str(path), "text": text})),
        reply(finish("done", "written", [1])),
    ]
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page, "write the document")
    card = page.locator("section.approval")
    shown = card.locator("pre.lines").first.inner_text()
    assert all(f"| line number {i} of the document" in shown for i in range(120))
    assert card.locator("progress").get_attribute("max") == "600"
    assert int(card.get_by_role("timer").inner_text().split("s")[0]) > 590
    assert not path.exists()
    again = card.locator("pre.lines").nth(1).inner_text()  # by the buttons (A180)
    assert again.startswith("create the new file") and str(path) in again
    page.get_by_role("button", name="Approve").click()
    assert "Result: DONE" in full_report(page)
    assert path.read_text() == text
    page.close()


def test_adding_and_removing_a_folder_in_settings(chromium, live, monkeypatch, tmp_path):
    # a made-up profile: tmp_path is inside the real AppData, which may never be added
    home = tmp_path / "home"
    (home / "AppData").mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home / "AppData"))
    extra = (tmp_path / "extra").resolve()
    extra.mkdir()
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Settings").first.click()
    folders_box = page.get_by_role("region", name="Folders")
    folders_box.get_by_label("Folder path").fill(str(home))
    folders_box.get_by_role("button", name="Add folder").click()
    page.get_by_role("alert").get_by_text("not allowed", exact=False).wait_for()
    folders_box.get_by_label("Folder path").fill(str(extra))
    folders_box.get_by_role("button", name="Add folder").click()
    confirm = folders_box.get_by_role("group", name="Confirm the folder")
    assert str(extra) in confirm.inner_text()
    assert not (live.env.data / "folders.json").exists()
    confirm.get_by_role("button", name="Yes, add it").click()
    folders_box.get_by_role("button", name="Remove").wait_for()
    assert str(extra) in folders_box.inner_text()
    assert str(extra).replace("\\", "\\\\") in (live.env.data / "folders.json").read_text()
    folders_box.get_by_role("button", name="Remove").click()
    folders_box.get_by_role("button", name="Remove").wait_for(state="detached")
    assert str(extra) not in folders_box.inner_text()
    page.close()


def test_a_request_outside_the_folders_is_explained_and_not_started(chromium, live):  # A203
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_label("What should Ghost do?").fill(r"Create a.txt in Q:\made-up")
    page.get_by_role("button", name="Start").click()
    words = page.get_by_text(r"Q:\made-up is not in one of your folders").first
    words.wait_for()
    assert page.get_by_role("button", name="Start").count() == 1 and live.launched == []
    page.close()


def test_the_search_question_a_reply_and_new_chat(chromium, live):
    """D65, D68: the words and the service are shown; a reply continues the task on screen and
    says what it cannot do; "New chat" starts fresh. The search is a fake."""
    live.llm.script = [
        reply(call("web__search", {"query": "agentic commerce"})),
        reply(call("web__search", '{"query": "\\u0073hops run by agents"}')),
        reply(finish("done", "Found one source.")),
        reply(finish("done", "Shorter.")),
        reply(call("fs__read_text", {"path": str(live.env.root / "a.txt")})),
        reply(finish("done", "Read it.")),
        reply(call("web__search", {"query": "again"})),
        reply(finish("done", "Could not search.")),
        reply(finish("done", "Fresh.")),
    ]
    page = chromium.new_page()
    page.goto(live.url)
    box = page.get_by_label("What should Ghost do?")

    def send(text):
        box.fill(text)
        page.get_by_role("button", name="Start").click()

    def ended(words):
        page.locator(".claim", has_text=words).wait_for()

    send("research agentic commerce")
    card = page.locator("section.approval")
    card.wait_for()
    text = card.inner_text()
    assert "search the web for: agentic commerce" in text and "Tavily" in text
    assert "not asked again" in text
    page.get_by_role("button", name="Approve").click()
    ended("Found one source.")
    # the second search was not asked: the host's own line shows it whole, as a note (A189)
    feed = page.locator(".timeline")
    assert "sending to Tavily (api.tavily.com): shops run by agents" in feed.inner_text()
    assert box.get_attribute("placeholder") == "Reply to continue"
    assert "research agentic commerce" in page.locator(".reply-hint").inner_text()

    send("make it shorter")
    ended("Shorter.")
    assert "research agentic commerce" in live.llm.seen[-1][1]["content"]

    send("read a.txt")
    card.wait_for()
    page.get_by_role("button", name="Approve").click()
    ended("Read it.")
    assert "cannot search or browse" in page.locator(".reply-hint").inner_text()

    send("search for it")
    ended("Could not search.")
    assert card.count() == 0  # refused without a question
    page.get_by_role("button", name="New chat").click()
    assert box.get_attribute("placeholder") == "Tell Ghost what to do..."

    send("start over")
    ended("Fresh.")
    assert [m["role"] for m in live.llm.seen[-1]] == ["system", "user"]
    page.get_by_role("button", name="Settings", exact=True).click()
    capabilities = page.get_by_role("region", name="Computer capabilities")
    capabilities.wait_for()
    assert "Web search" in capabilities.inner_text() and "Tavily" in capabilities.inner_text()
    page.close()


def test_connecting_a_service_and_ticking_its_tools(chromium, live):  # D66
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Connections").click()
    github = page.get_by_role("region", name="GitHub")
    field = github.get_by_label("Token for GitHub")
    assert field.get_attribute("type") == "password"
    field.fill(SERVICE_TOKEN)
    github.get_by_role("button", name="Connect").click()
    box = github.get_by_label("delete_repository")
    box.wait_for()
    assert not box.is_checked() and github.get_by_label("issue_write").is_checked()
    assert SERVICE_TOKEN not in page.content()
    box.click()
    page.wait_for_function("() => [...document.querySelectorAll('input:checked')].length === 3")
    github.get_by_role("button", name="Disconnect").click()
    field.wait_for()
    assert "Delete the token at GitHub" in page.get_by_role("alert").first.inner_text()

    own = page.get_by_role("region", name="Your own server")
    own.get_by_label("Server address").fill("https://mcp.made-up.example/mcp")
    own.get_by_role("button", name="Add server").click()
    confirm = own.get_by_role("group", name="Confirm the server")
    assert "mcp.made-up.example" in confirm.inner_text()
    assert [host for host, _ in live.world.connected if host == "mcp.made-up.example"] == []
    page.close()


# The typing effect's 30 ms timer never fires here, so what it does is seen without a race.
HELD_TYPING = """
    const set = window.setInterval.bind(window), clear = window.clearInterval.bind(window);
    window.__typing = new Set();
    window.setInterval = (fn, ms) => {
      if (ms !== 30) return set(fn, ms);
      const id = set(() => {}, 1e9);
      window.__typing.add(id);
      return id;
    };
    window.clearInterval = (id) => { window.__typing.delete(id); clear(id); };
"""


def ask(page, text: str, answer: str) -> None:
    page.get_by_label("What should Ghost do?").fill(text)
    page.get_by_role("button", name="Start").click()
    page.locator(".claim", has_text=answer).wait_for()


def test_typing_a_click_shows_all_no_replay_and_leaving_stops_the_timer(chromium, live):  # A230
    live.llm.script = [reply(finish("done", f"answer {n} " + "word " * 100)) for n in (1, 2)]
    page = chromium.new_page(reduced_motion="no-preference")
    page.add_init_script(HELD_TYPING)
    page.goto(live.url)
    typing, running = page.locator(".typing-top"), "() => window.__typing.size"
    ask(page, "first", "answer 1")
    typing.wait_for()
    page.locator(".typing").click()
    typing.wait_for(state="detached")
    assert page.evaluate(running) == 0
    ask(page, "second", "answer 2")
    typing.wait_for()
    assert typing.count() == 1 and page.evaluate(running) == 1  # the older answer stays whole
    page.get_by_role("button", name="Settings", exact=True).click()  # leaving midway
    page.get_by_role("region", name="Computer capabilities").wait_for()
    assert page.evaluate(running) == 0
    page.get_by_role("navigation").get_by_role("button", name="first").click()
    page.locator(".claim", has_text="answer 2").wait_for()
    assert typing.count() == 0 and page.evaluate(running) == 0
    page.close()


def test_a_chat_is_one_entry_with_every_turn(chromium, live):  # A231
    words = ["one", "two", "three", "four", "five"]
    live.llm.script = [reply(finish("done", f"answer {w}")) for w in words]
    page = chromium.new_page(reduced_motion="reduce")
    page.goto(live.url)
    entries = page.locator(".task-list button")
    asked = page.locator(".from-user p")
    hint = page.locator(".dock > .hint")
    ask(page, "alpha", "answer one")
    ask(page, "alpha again", "answer two")
    ask(page, "alpha once more", "answer three")
    assert entries.count() == 1 and "alpha" in entries.inner_text()
    assert asked.all_inner_texts() == ["alpha", "alpha again", "alpha once more"]
    page.get_by_role("button", name="New chat").click()
    ask(page, "beta", "answer four")
    assert entries.count() == 2 and asked.all_inner_texts() == ["beta"]
    entries.filter(has_text="alpha").click()
    assert asked.all_inner_texts() == ["alpha", "alpha again", "alpha once more"]
    assert "only the newest chat" in hint.inner_text()
    ask(page, "gamma", "answer five")  # from the older chat: a new one
    assert entries.count() == 3 and asked.all_inner_texts() == ["gamma"]
    follow_ups = [any("EARLIER IN THIS CHAT" in str(m) for m in sent) for sent in live.llm.seen]
    assert follow_ups == [False, True, True, False, False]
    page.close()


def test_signing_in_shows_both_hosts_then_connected(chromium, live):  # D73
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Connections").click()
    notion = page.get_by_role("region", name="Notion")
    notion.get_by_role("button", name="Connect", exact=True).click()
    confirm = notion.get_by_role("group", name="Confirm the sign-in to Notion")
    assert confirm.inner_text().count("mcp.notion.com") == 2
    assert live.world.signin.opened == []  # nothing before the yes
    confirm.get_by_role("button", name="Open the sign-in page").click()
    notion.get_by_role("button", name="Disconnect").wait_for()
    content = page.content()
    assert not [s for s in live.world.signin.issued if s in content]
    notion.get_by_role("button", name="Disconnect").click()
    notion.get_by_role("button", name="Connect", exact=True).wait_for()
    assert len(live.world.signin.revoked) == 2
    page.close()


def test_undo_in_the_page_lists_what_goes_back_and_asks(chromium, live):  # D82
    ready_to_undo(live.session, live.env)
    a, b = live.env.root / "a.txt", live.env.root / "b.txt"
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Approve").click()
    page.get_by_role("button", name="Undo changes...").click()
    card = page.locator("section.approval")
    card.wait_for()
    assert f"move {b} -> {a}" in card.inner_text() and b.exists()
    page.get_by_role("button", name="Approve").click()
    page.get_by_text("Took back 1 change(s).").wait_for()
    assert a.exists() and not b.exists()
    assert page.get_by_role("button", name="Undo changes...").count() == 0
    page.close()


def test_after_an_undo_in_an_older_chat_no_reply_is_offered_there(chromium, live):  # A293
    ready_to_undo(live.session, live.env)
    live.llm.script = [*move_script(live.env), reply(finish("done", "answer two"))]
    page = chromium.new_page(reduced_motion="reduce")
    page.goto(live.url)
    start_task(page, "alpha")
    page.get_by_role("button", name="Approve").click()
    page.get_by_role("button", name="Undo changes...").wait_for()
    page.get_by_role("button", name="New chat").click()
    ask(page, "beta", "answer two")
    page.locator(".task-list button").filter(has_text="alpha").click()
    page.get_by_role("button", name="Undo changes...").click()
    page.get_by_role("button", name="Approve").click()
    page.get_by_text("Took back 1 change(s).").wait_for()
    hint = page.locator(".dock > .hint")
    assert "only the newest chat" in hint.inner_text() and "Continues:" not in hint.inner_text()
    page.close()


def test_a_schedule_is_made_run_resumed_and_deleted_in_the_page(chromium, live, caplog):  # D85, D86
    live.session._timeout = 1.0  # the first question is left unanswered
    live.llm.script = [live.llm.script[0]]
    page = chromium.new_page()
    page.goto(live.url)
    page.get_by_role("button", name="Schedules").click()
    page.get_by_label("What should Ghost do?").first.fill("move a.txt <b>to</b> b.txt")
    page.get_by_label("How often").select_option("weekly")
    page.get_by_label("Day", exact=True).select_option("2")
    page.get_by_label("Time").fill("09:30")
    page.get_by_role("button", name="Add schedule").click()
    page.get_by_text("Every Wednesday at 09:30").wait_for()
    assert page.locator("b").count() == 0  # the request is text
    page.get_by_role("button", name="Run now").click()
    page.locator("section.approval").wait_for()  # it was a click: the question comes forward
    page.get_by_role("button", name="Schedules").click()
    page.locator("summary", has_text="waits for you").wait_for()
    assert (live.env.root / "a.txt").exists()

    # the list of tasks that wait, on the start screen
    live.session._timeout = 120.0
    live.llm.script = [move_script(live.env)[0], reply(finish("done", "moved", []))]
    page.get_by_role("button", name="New task").click()
    assert page.get_by_role("button", name="Resume").count() == 0  # not on the start screen
    entry = page.get_by_role("navigation").get_by_role("button", name="Waiting for you")
    entry.click()
    waiting = page.get_by_role("region", name="Waiting for you")
    waiting.get_by_role("button", name="Resume").click()
    try:
        page.locator("section.approval").wait_for()  # asked again
    except PlaywrightError:  # rare, cause unknown (A326): say more
        pytest.fail(
            f"no question after Resume. The page: {page.inner_text('body')}\nThe log: {caplog.text}"
        )
    page.get_by_role("button", name="Approve").click()
    assert "Result: DONE" in full_report(page)
    assert (live.env.root / "b.txt").exists()
    page.get_by_role("button", name="New task").click()
    assert waiting.count() == 0 and entry.count() == 0

    # delete the schedule, asked once more
    page.get_by_role("button", name="Schedules").click()
    page.get_by_role("button", name="Delete").click()
    page.get_by_role("button", name="Keep it").click()
    page.get_by_role("button", name="Delete").click()
    page.get_by_role("button", name="Yes, delete this schedule").click()
    page.get_by_text("Every Wednesday at 09:30").wait_for(state="detached")
    page.close()


def test_a_refused_start_keeps_the_reply_and_a_timed_question_stays_back(  # A322, A325
    chromium, live, monkeypatch
):
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Approve").click()
    page.get_by_text("Full report", exact=True).wait_for()

    # a timed run begins in the instant before the server reads the page's next start
    session, handle = live.session, live.session.handle
    now = datetime.now()
    s = schedules.new("move b.txt to a.txt", "daily", f"{now:%H:%M}", "", 0, now)
    schedules.save(live.env.data, [s.model_copy(update={"since": "2026-01-01 00:00:00"})])
    src, dst = str(live.env.root / "b.txt"), str(live.env.root / "a.txt")
    live.llm.script = [reply(call("fs__move", {"src": src, "dst": dst}))]

    def raced(who, msg):
        if type(msg).__name__ == "Start":
            session.tick()
        handle(who, msg)

    monkeypatch.setattr(session, "handle", raced)
    page.get_by_role("button", name="New task").click()
    page.get_by_label("What should Ghost do?").fill("something else")
    page.get_by_role("button", name="Start").click()
    page.get_by_text("Not started: another task was already running").first.wait_for()
    assert page.locator("section.approval").count() == 0  # the timed question stays back
    page.get_by_role("navigation").get_by_text("move a.txt to b.txt").click()
    page.get_by_placeholder("Reply to continue").wait_for()
    session.stop()
    page.close()


def test_a_stopped_task_has_a_resume_button_and_can_be_deleted(chromium, live):
    live.llm.script = [live.llm.script[0]]
    page = chromium.new_page()
    page.goto(live.url)
    start_task(page)
    page.get_by_role("button", name="Stop").click()
    page.get_by_text("A question it had is asked again").wait_for()
    assert page.get_by_role("button", name="Resume").is_enabled()
    page.get_by_role("navigation").get_by_role("button", name="Waiting for you").click()
    waiting = page.get_by_role("region", name="Waiting for you")
    waiting.get_by_role("button", name="Delete").click()
    waiting.get_by_role("button", name="Yes, delete this task").click()
    waiting.get_by_text("Nothing waits for you.").wait_for()
    assert (live.env.root / "a.txt").exists()
    page.close()
