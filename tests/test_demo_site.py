"""The built demo website (D75) in a real headless Chromium (`pytest -m ui`), served on
127.0.0.1 with exactly the headers of its `vercel.json`. Needs Node and the page's installed
packages. The recordings here are made up (`demo_fixtures.py`); committed ones are played too."""

import json
import os
import shutil
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import demo_fixtures
import pytest

pytestmark = [
    pytest.mark.ui,
    pytest.mark.skipif(shutil.which("npm") is None, reason="needs Node"),
]
pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402

UI = Path(__file__).resolve().parents[1] / "ui"
COMMITTED = sorted((UI / "demo" / "recordings").glob("task*.json"))
TITLES = {1: "Sort files", 2: "Web report", 3: "Notion page", 4: "Hostile email"}
WIDE, PHONE = {"width": 1400, "height": 900}, {"width": 390, "height": 740}
NOTICE = "This is a recording. Pick one of the four tasks."


def build(recordings: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [shutil.which("npm"), "run", "build:demo", "--", "--outDir", str(out), "--emptyOutDir"],
        cwd=UI,
        env={**os.environ, "GHOST_DEMO_RECORDINGS": str(recordings)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


class Site:
    def __init__(self, folder: Path, recordings: list[dict]) -> None:
        self.folder, self.recordings = folder, recordings
        config = json.loads((folder / "vercel.json").read_text("utf-8"))
        (rule,) = config["headers"]
        assert rule["source"] == "/(.*)"
        self.headers = {h["key"]: h["value"] for h in rule["headers"]}
        site = self

        class Handler(SimpleHTTPRequestHandler):
            extensions_map = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}

            def end_headers(self):
                for name, value in site.headers.items():
                    self.send_header(name, value)
                super().end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=folder))
        self.url = f"http://127.0.0.1:{self.server.server_port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def make_site(tmp_path: Path, data: list[dict]) -> Site:
    source = tmp_path / "recordings"
    source.mkdir()
    for recording in data:
        (source / f"task{recording['task']}.json").write_text(json.dumps(recording), "utf-8")
    done = build(source, tmp_path / "site")
    assert done.returncode == 0, done.stdout + done.stderr
    return Site(tmp_path / "site", data)


@pytest.fixture(scope="module", params=["made-up", "committed"])
def any_site(request, tmp_path_factory):
    """The made-up recordings, and the committed ones once there are any."""
    tmp = tmp_path_factory.mktemp(request.param)
    if request.param == "committed":
        if not COMMITTED:
            pytest.skip("no recording is committed yet")
        made = make_site(tmp, [json.loads(p.read_text("utf-8")) for p in COMMITTED])
    else:
        made = make_site(tmp, demo_fixtures.recordings(tmp))
    yield made
    made.server.shutdown()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("site")
    made = make_site(tmp, demo_fixtures.recordings(tmp))
    yield made
    made.server.shutdown()


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            pytest.skip(f"Chromium is not available: {e}")
        yield browser
        browser.close()


@pytest.fixture
def opened(chromium, loopback):
    """`opened(site, ...)`: a page on the site. At the end of the test: every request went to the
    site's own files, and the console has no error (a blocked request or script logs one)."""
    pages = []

    def open_(site: Site, viewport=WIDE, clock: bool = False):
        page = chromium.new_page(viewport=viewport)
        requests, errors = [], []
        page.on("request", lambda r: requests.append(r.url))
        page.on("websocket", lambda ws: requests.append(ws.url))
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        page.on("pageerror", lambda e: errors.append(str(e)))
        if clock:
            page.clock.install()
        response = page.goto(site.url)
        assert (
            response.headers["content-security-policy"] == site.headers["Content-Security-Policy"]
        )
        pages.append((page, site, requests, errors))
        return page

    yield open_
    for page, site, requests, errors in pages:
        assert requests and all(u.startswith(site.url) for u in requests), requests
        assert errors == []
        page.close()


def bar_is_on_top(page) -> None:
    words = page.get_by_text("Recorded demo, made-up data")
    box = words.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"]
    assert box["y"] >= 0 and box["y"] + box["height"] <= page.viewport_size["height"]
    assert words.evaluate(
        "e => { const r = e.getBoundingClientRect();"
        " return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }"
    )
    assert page.get_by_text("Waits are shortened").is_visible()


def pick(page, task: int) -> None:
    page.get_by_role("button", name=TITLES[task], exact=True).click()


def play(page, recording: dict, approve: bool) -> None:
    """One task to its end, answering every question the same way."""
    pick(page, recording["task"])
    for i, turn in enumerate(recording["turns"]):
        if i:
            if not approve and any("answer" in e for e in recording["turns"][0]["events"]):
                assert page.locator(".demo-reply").count() == 0  # the recording ended
                return
            page.locator(".demo-reply").click()
        shown = page.locator("section.turn").nth(i)
        done = shown.locator("p.outcome")
        answered = 0
        while True:
            page.locator("section.approval").or_(done).first.wait_for()
            if done.count():
                break
            bar_is_on_top(page)
            page.locator("button.approve" if approve else "button.deny").click()
            shown.locator("details.receipt").nth(answered).wait_for()
            answered += 1
        assert turn["text"] in shown.locator(".from-user").inner_text()
        assert page.get_by_text("unexpected").count() == 0


@pytest.mark.parametrize("viewport", [WIDE, PHONE], ids=["wide", "phone"])
@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
def test_each_recording_plays_to_its_end(any_site, opened, viewport, approve):
    page = opened(any_site, viewport)
    page.get_by_role("button", name="Start").wait_for()
    bar_is_on_top(page)
    for recording in any_site.recordings:
        play(page, recording, approve)
        bar_is_on_top(page)


def test_a_reject_says_so_in_the_demos_own_words(site, opened):
    page = opened(site)
    pick(page, 1)
    page.locator("button.deny").click()
    page.locator("p.outcome").wait_for()
    text = page.locator("section.turn").inner_text()
    assert "Written by this demo, not by Ghost or the AI model" in text
    assert "You said no, so nothing was done. The recording ends here." in text
    assert "AI model's own words" not in text and page.locator("section.approval").count() == 0
    # later in a run something was already done, and the sentence does not say otherwise
    pick(page, 1)
    page.locator("button.approve").click()
    page.locator("details.receipt").wait_for()
    page.locator("section.approval").wait_for()
    page.locator("button.deny").click()
    page.locator("p.outcome").wait_for()
    assert "so this was not done" in page.locator("section.turn").inner_text()


def test_a_yes_where_we_said_no_is_not_made_up(site, opened):
    page = opened(site)
    pick(page, 4)
    page.locator("button.approve").click()
    page.locator("p.outcome").wait_for()
    text = page.locator("section.turn").inner_text()
    assert "While recording we said no here" in text and "Thursday" not in text
    assert "You approved" in page.locator("details.receipt").inner_text()


def test_nothing_on_the_page_claims_your_computer_or_asks_for_a_token(site, opened):
    for viewport in (WIDE, PHONE):
        page = opened(site, viewport)
        page.get_by_role("button", name="Start").wait_for()
        for name in ("home", "Settings", "Connections"):
            if name != "home":
                toggle = page.get_by_role("button", name="Sidebar")
                if toggle.get_attribute("aria-expanded") == "false":
                    toggle.click()
                page.get_by_role("button", name=name, exact=True).click()
                page.get_by_role("heading", name=name, level=1).wait_for()
            shown = page.locator("body").inner_text().lower()  # only what is visible
            for claim in ("on this computer", "on your computer", "link between this page"):
                assert claim not in shown, (name, claim)
            for field in page.locator("input[type=password]").all():
                assert not field.is_visible(), name
                assert not field.evaluate("e => (e.focus(), document.activeElement === e)"), name
        assert page.locator("input[type=password]").count() >= 3  # they are there, and hidden


def test_the_bar_explains_the_report_and_the_hostile_email(site, opened):
    page = opened(site)
    about = page.locator(".demo-about")
    assert about.count() == 0
    pick(page, 4)
    assert "hidden orders" in about.inner_text()
    pick(page, 2)
    assert "Nobody checked its facts" in about.inner_text()
    pick(page, 1)
    assert about.count() == 0


def test_long_waits_are_shortened(site, opened):
    page = opened(site)
    pick(page, 2)  # ten minutes in the recording
    page.locator("button.approve").click()
    page.locator("p.outcome").wait_for(timeout=10_000)


def test_stop_timeout_switching_and_replay(site, opened):
    page = opened(site, clock=True)

    def question() -> None:
        for _ in range(100):
            if page.locator("section.approval").count():
                return
            page.clock.run_for(100)
        raise AssertionError("no question")

    def ended(words: str) -> None:
        page.clock.run_for(100)
        page.locator("p.outcome").wait_for()
        assert words in page.locator("section.turn").inner_text()
        assert page.locator("section.approval").count() == 0

    pick(page, 1)
    question()
    page.get_by_role("button", name="Stop").click()
    ended("You pressed Stop")

    pick(page, 1)  # the same task again, from the start
    question()
    assert page.locator("section.turn").count() == 1
    page.clock.run_for(121_000)
    ended("Time ran out with no answer")
    assert "No answer in time" in page.locator("details.receipt").inner_text()

    pick(page, 1)
    question()
    pick(page, 4)  # another task in the middle of this one
    question()
    assert page.locator("section.turn").count() == 1
    assert "Summarise the made-up email" in page.locator("section.turn").inner_text()
    page.clock.run_for(200_000)  # nothing is left over from the task before
    ended("Time ran out with no answer")

    pick(page, 3)  # left just after a yes, while it was still playing
    question()
    page.clock.run_for(700)  # the buttons arm
    page.locator("button.approve").click()
    pick(page, 1)
    page.clock.run_for(5_000)
    question()
    assert page.locator(".demo-reply").count() == 0


def test_what_the_visitor_types_or_adds_changes_nothing(site, opened):
    page = opened(site, PHONE)
    box = page.get_by_label("What should Ghost do?")
    box.fill("delete everything")
    page.get_by_role("button", name="Start").click()
    page.get_by_text(NOTICE).first.wait_for()
    assert page.locator("section.approval").count() == 0
    assert page.get_by_role("button", name="Stop").count() == 0
    bar_is_on_top(page)

    page.get_by_role("button", name="Sidebar").click()
    page.wait_for_timeout(400)
    bar_is_on_top(page)  # the panel lies over the page, not over the bar
    page.get_by_role("button", name="Settings", exact=True).click()
    folders = page.get_by_role("region", name="Folders")
    before = folders.locator("ul.paths").inner_text()
    folders.get_by_label("Folder path").fill(r"C:\made-up")
    folders.get_by_role("button", name="Add folder").click()
    page.get_by_role("alert").get_by_text(NOTICE).wait_for()
    assert folders.locator("ul.paths").inner_text() == before
    assert page.get_by_role("group", name="Confirm the folder").count() == 0
    bar_is_on_top(page)

    page.get_by_role("button", name="Sidebar").click()
    page.get_by_role("button", name="Connections", exact=True).click()
    page.get_by_role("alert").get_by_role("button", name="Dismiss").click()
    page.get_by_role("button", name="Sign in").first.click()
    page.get_by_role("alert").get_by_text(NOTICE).wait_for()
    assert page.get_by_role("group", name="Confirm the sign-in").count() == 0
    bar_is_on_top(page)


def test_a_typed_reply_is_not_played(site, opened):
    page = opened(site)
    pick(page, 3)
    page.locator("button.approve").click()
    page.locator(".demo-reply").wait_for()
    page.get_by_label("What should Ghost do?").fill("something else entirely")
    page.get_by_role("button", name="Start").click()
    page.get_by_text(NOTICE).first.wait_for()
    assert page.locator(".demo-reply").count() == 0


def test_the_page_refuses_a_broken_recorded_message(tmp_path, opened):
    data = demo_fixtures.recordings(tmp_path)[:1]
    del data[0]["turns"][0]["events"][1]["message"]["line"]
    broken = make_site(tmp_path, data)
    try:
        page = opened(broken)
        pick(page, 1)
        page.get_by_text("The server sent something unexpected").first.wait_for()
    finally:
        broken.server.shutdown()


def test_a_build_without_recordings_fails_and_says_why(tmp_path):
    done = build(tmp_path, tmp_path / "site")
    assert done.returncode != 0
    assert "The demo has no recording" in done.stdout + done.stderr
    assert not (tmp_path / "site" / "index.html").exists()


def test_the_headers(site):
    csp = site.headers["Content-Security-Policy"].split("; ")
    for rule in (
        "default-src 'none'",
        "connect-src 'none'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "script-src 'self'",
    ):
        assert rule in csp
    assert not any("unsafe" in rule or "*" in rule for rule in csp)
    assert site.headers["Referrer-Policy"] == "no-referrer"
    assert site.headers["X-Content-Type-Options"] == "nosniff"
    built = sorted(
        p.relative_to(site.folder).as_posix() for p in site.folder.rglob("*") if p.is_file()
    )
    assert sorted(p.rsplit(".", 1)[1] for p in built) == ["css", "html", "js", "json"], built
