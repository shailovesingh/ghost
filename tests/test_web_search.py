"""`web.search` (D65): the two services against local fakes, the policy, the key and the prompt.
Nothing here reaches the internet."""

import contextlib
import io
import json
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
from functools import partial
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ddgs
import pytest
from box_support import ScriptedBox
from conftest import FakeApprover, make_env
from ddgs.engines import ENGINES
from fake_llm import FakeLLM, call, finish, reply
from fake_search import HIT, FakeSearch
from pydantic import ValidationError

from ghost.__main__ import main
from ghost.agent import host as host_module
from ghost.agent.graph import resume_task, run_task
from ghost.agent.host import run_task_boxed
from ghost.agent.messages import (
    BROWSER_RULES,
    WEB_RULES,
    History,
    agent_tool_names,
    assistant_message,
    build_tools,
    estimate_tokens,
    observation_content,
    system_prompt,
)
from ghost.agent.record import LIMITS, audit_kind
from ghost.agent.store import TaskStore
from ghost.api.messages import summarize
from ghost.api.session import earlier_record
from ghost.config import Settings
from ghost.executor import Executor
from ghost.llm import LLM
from ghost.log import redact, setup_logging
from ghost.memory import MemoryRefused, MemoryStore
from ghost.security.approval import ApprovalResult
from ghost.storage import AuditLog
from ghost.tools import default_registry
from ghost.tools import web as web_mod
from ghost.tools.base import CancelToken, Interrupted, Observation, ToolError
from ghost.tools.browser.proxy import FilterProxy

# Not shaped like any known key: only redaction by value can hide it.
KEY = "made-up-search-key-0123456789"
AGENT_TOOLS = frozenset({"web.search", "fs.read_text", "sys.info"})


def searching(tmp_path, **kw):
    fake = FakeSearch()
    env = make_env(tmp_path, desktop_apps=(), search=fake, agent_tools=AGENT_TOOLS, **kw)
    return env, fake


def search(env, query="agentic commerce", caller="agent", task_id="0a0b0c0d"):
    return env.executor.execute("web.search", {"query": query}, caller=caller, task_id=task_id)


# --- the arguments -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   ",
        "a" * 201,
        "two\nlines",
        "tab\there",
        "bell\x07",
        "zero\u200bwidth",
        "bidi\u202eoverride",
        "line\u2028separator",
        "tag\U000e0041",
        "variation\ufe0f",
        "no\xa0break",
    ],
)
def test_a_query_that_is_not_one_line_of_visible_text_is_refused(tmp_path, query):
    env, fake = searching(tmp_path)
    assert search(env, query).status == "invalid"
    assert fake.queries == [] and env.approver.requests == []


def test_an_ordinary_query_of_the_longest_length_is_sent_as_it_is(tmp_path):
    env, fake = searching(tmp_path)
    query = ('caf\u00e9 "quoted" C:\\path ' + "x" * 200)[:200]
    assert search(env, query).ok and fake.queries == [query]


# --- the policy --------------------------------------------------------------------------------


def test_asked_once_then_allowed_with_a_row_before_every_search(tmp_path):
    seen = []
    env, fake = searching(tmp_path)
    fake.on_send = lambda q: seen.append((env.rows()[-1]["status"], env.rows()[-1]["decision"]))
    first, second = search(env, "one"), search(env, "two")
    assert first.ok and second.ok and fake.queries == ["one", "two"]
    assert seen == [("started", "ask"), ("started", "allow")]  # written before it left
    (request,) = env.approver.requests
    assert request.ops[0] == "search the web for: one"
    assert request.ops[1] == "service: DuckDuckGo (html.duckduckgo.com)"
    assert "not asked again (at most 5 in all)" in request.ops[2]
    assert "Their words are shown in the steps" in request.ops[2]
    assert request.ops[3] == "the search results will be sent to api.groq.com (the LLM provider)"
    assert not env.executor.web.private_read  # public results set no D29 mark


def test_the_question_names_tavily_when_there_is_a_key(tmp_path):
    env, _ = searching(tmp_path, settings_kw={"tavily_api_key": KEY})
    search(env)
    assert env.approver.requests[0].ops[1] == "service: Tavily (api.tavily.com)"


def test_a_person_at_the_console_is_asked_too(tmp_path):
    env, fake = searching(tmp_path)
    assert search(env, caller="cli").ok
    (request,) = env.approver.requests
    assert not any("LLM provider" in line for line in request.ops) and fake.queries


def test_a_no_sends_nothing_and_the_next_search_is_asked_again(tmp_path):
    env, fake = searching(tmp_path)
    env.approver.approve = False
    assert search(env).denied_by == "user" and fake.queries == []
    env.approver.approve = True
    assert search(env).ok and len(env.approver.requests) == 2


def test_the_sixth_search_of_a_task_is_refused(tmp_path):
    env, fake = searching(tmp_path)
    results = [search(env, f"q{i}") for i in range(7)]
    assert [r.ok for r in results] == [True] * 5 + [False] * 2 and len(fake.queries) == 5
    assert results[5].denied_by == "policy" and "at most 5" in results[5].error
    env.executor.end_task()  # a new task: the count and the approval are gone
    assert search(env, "again").ok and len(env.approver.requests) == 2


def test_refused_after_a_private_read(tmp_path):
    env, fake = searching(tmp_path)
    (env.root / "notes.txt").write_text("private")
    assert env.executor.execute("fs.read_text", {"path": str(env.root / "notes.txt")},
                                caller="agent").ok  # fmt: skip
    asked = len(env.approver.requests)
    obs = search(env)
    assert obs.denied_by == "policy" and "read file text" in obs.error
    assert "Search first, then read files; or start a new chat" in obs.error
    assert fake.queries == [] and len(env.approver.requests) == asked


def test_refused_after_a_private_read_although_a_search_was_already_approved(tmp_path):
    env, fake = searching(tmp_path)
    assert search(env, "before").ok
    env.executor.web.private_read = True
    assert not search(env, "after").ok and fake.queries == ["before"]


def test_a_read_while_the_question_is_open_refuses_the_search(tmp_path):
    env, fake = searching(tmp_path)

    class ReadsMeanwhile(FakeApprover):
        def ask(self, request):
            env.executor.web.private_read = True
            return super().ask(request)

    env.executor.approver = ReadsMeanwhile()
    obs = search(env)
    assert obs.status == "denied" and fake.queries == []
    assert not env.executor.web.search_approved


def test_an_answer_for_another_prompt_approves_nothing(tmp_path):
    env, fake = searching(tmp_path)
    env.approver.hash_override = "0" * 64
    assert not search(env).ok and fake.queries == []
    assert not env.executor.web.search_approved and env.executor.web.searches == 0


def test_a_call_held_as_allowed_is_decided_again_before_it_runs(tmp_path):
    env, fake = searching(tmp_path)
    search(env, "first")
    prepared = env.executor.prepare("web.search", {"query": "second"}, caller="agent")
    assert prepared.request is None
    env.executor.web.private_read = True
    token = env.executor.hold(prepared)
    assert env.executor.commit(env.executor.take(token)).status == "denied"
    assert fake.queries == ["first"]


def test_a_search_does_not_run_without_an_audit_row(tmp_path, monkeypatch):
    env, fake = searching(tmp_path)
    search(env, "first")

    def broken(**kw):
        raise OSError("disk full")

    monkeypatch.setattr(env.audit, "record", broken)
    obs = search(env, "second")  # allowed without a question: still not unaudited
    assert not obs.ok and "audit log unavailable" in obs.error and fake.queries == ["first"]


def test_switched_off_it_is_not_offered_and_the_policy_refuses_it(tmp_path):
    env, fake = searching(tmp_path, settings_kw={"web_search": False})
    obs = search(env, caller="cli")
    assert obs.denied_by == "policy" and "GHOST_WEB_SEARCH" in obs.error and fake.queries == []
    registry = default_registry()
    assert "web.search" not in agent_tool_names(registry, env.settings)
    assert "web.search" in agent_tool_names(registry, Settings())  # on by default


# --- the mark and the count in the audit log ----------------------------------------------------


def test_the_audit_log_counts_searches_and_does_not_take_one_for_a_private_read(tmp_path):
    env, _ = searching(tmp_path)
    for i in range(2):
        search(env, f"q{i}")
    env.approver.approve = False
    env.executor.end_task()
    search(env, "refused")  # not counted
    assert env.audit.searches_sent("0a0b0c0d") == 2 and env.audit.searches_sent("ffffffff") == 0
    assert env.audit.read_private("0a0b0c0d") is False
    env.audit.record(caller="agent", tool="fs.read_text", risk=1, status="ok", task_id="0a0b0c0d")
    assert env.audit.read_private("0a0b0c0d") is True


def test_a_search_that_left_is_never_sent_again_by_a_resume(tmp_path):
    env, _ = searching(tmp_path)
    search(env, "one")
    search(env, "two")
    assert [audit_kind(r) for r in env.rows()] == ["ran", "ran"]
    read = {"tool": "sys.info", "decision": "allow", "risk": 0, "approved": None, "status": "ok"}
    assert audit_kind(read) == "again"


def test_after_a_resume_the_search_is_asked_again_and_the_count_is_kept(tmp_path):
    env, fake = searching(tmp_path)
    store = TaskStore(env.data)
    asks = [reply(call("web__search", {"query": f"q{i}"})) for i in range(3)]

    def interrupt(n):
        if n == 3:
            raise KeyboardInterrupt

    stop = FakeLLM(*asks, on_chat=interrupt)
    first = run_task("research", stop, env.executor, env.registry, store=store, out=io.StringIO())
    assert first.resumable and fake.queries == ["q0", "q1"] and len(env.approver.requests) == 1
    again = Executor(env.registry, env.settings, env.audit, env.approver, search=fake,
                     cancel=CancelToken(), agent_tools=AGENT_TOOLS)  # fmt: skip
    more = [reply(call("web__search", {"query": f"r{i}"})) for i in range(4)]
    llm = FakeLLM(*more, reply(finish("failed", "enough")))
    result = resume_task(first.task_id, llm, again, env.registry, store, out=io.StringIO())
    assert fake.queries == ["q0", "q1", "r0", "r1", "r2"]  # five in all
    assert len(env.approver.requests) == 2  # asked again after the resume
    assert result.actions[-1].denied_by == "policy" and "at most 5" in result.actions[-1].error
    assert not result.private


# --- what the results look like -----------------------------------------------------------------


def test_results_are_cut_cleaned_and_only_web_addresses(tmp_path):
    env, fake = searching(tmp_path)
    fake.results = [
        {"title": "T" * 500, "url": "https://a.example/" + "p" * 500, "extract": "E" * 2000},
        {"title": "bad\x1b[2J\u202e\nline", "url": "http://b.example/", "extract": "x\x00y"},
        {"title": "script", "url": "javascript:alert(1)", "extract": ""},
        {"title": "file", "url": "file:///C:/secret.txt", "extract": ""},
        {"title": "no host", "url": "https:///path", "extract": ""},
        {"title": "broken", "url": "https://[", "extract": ""},
        *[{"title": "more", "url": f"https://c.example/{i}", "extract": ""} for i in range(9)],
    ]
    results = search(env).data["results"]
    assert len(results) == 5
    assert [len(results[0][k]) for k in ("title", "url", "extract")] == [150, 300, 700]
    # the control and bidi characters are gone, a line break is a space
    assert results[1] == {"title": "bad[2J line", "url": "http://b.example/", "extract": "xy"}
    assert all(r["url"].startswith(("http://", "https://")) for r in results)


def _result(n, chars=700):
    hits = [
        {"title": f"Title {n}-{i}", "url": f"https://s{n}.example/{i}", "extract": '"' * chars}
        for i in range(5)
    ]
    return Observation(ok=True, tool="web.search", status="ok", data={"results": hits})


def test_a_large_result_is_made_to_fit_without_losing_a_source():
    text = observation_content("web__search", _result(1), cap=2000)
    assert len(text) <= 2000 and json.loads(text)["truncated"]
    assert [r["url"] for r in json.loads(text)["untrusted_data"]["results"]] == [
        f"https://s1.example/{i}" for i in range(5)
    ]


def test_an_old_search_result_keeps_its_titles_and_addresses_when_shrunk():
    history = History.start("system", "task")
    for n in range(3):
        history.add(assistant_message("", [(f"c{n}", "web__search", "{}")]))
        history.answer_observation(f"c{n}", "web__search", _result(n))
    assert history.fit([], 3500)
    old = history.messages[3]["content"]
    assert old.startswith("[older result removed to save space]") and len(old) < 600
    assert all(f"https://s0.example/{i}" in old and f"Title 0-{i}" in old for i in range(5))
    assert '\\"\\"' not in old  # the extracts are gone
    assert "https://s0.example/4" in history.messages[3]["content"]
    history.fit([], 100)  # and if that is not enough, the old sources go, not the task
    assert "https://s0.example" not in history.messages[3]["content"]


def test_the_prompt_text_added_is_small():
    """D65, D69: the rules and the tool's schema, about four characters a token."""
    browser_line = BROWSER_RULES[BROWSER_RULES.index("To search in the browser") :]
    assert len(WEB_RULES) + len(browser_line) <= 800  # about 200 tokens
    specs, _ = build_tools([default_registry().get("web.search")])
    assert estimate_tokens([], specs[:1]) < 150


def test_the_model_is_told_the_date_with_web_search():  # A202
    from datetime import date

    today = f"Today is {date.today().isoformat()}."
    assert today in system_prompt([], [], web_search=True)
    assert "Today is" not in system_prompt([], [])


# --- the key -----------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_key_means_no_key(monkeypatch, value):
    monkeypatch.setenv("GHOST_TAVILY_API_KEY", value)
    assert Settings().tavily_api_key is None and Settings().secret_values() == []


def test_every_configured_secret_is_redacted_everywhere(tmp_path, capsys):
    settings = Settings(data_dir=tmp_path, groq_api_key="groqsecretvalue1", tavily_api_key=KEY)
    secrets = settings.secret_values()
    assert secrets == ["groqsecretvalue1", KEY]
    setup_logging("INFO", secrets=secrets)
    __import__("logging").getLogger("ghost.test").warning("the key is %s", KEY)
    assert KEY not in capsys.readouterr().err
    audit = AuditLog(tmp_path / "ghost.db", secrets)
    audit.record(caller="cli", tool="t", status="ok", args_json=KEY, reason=KEY, error=KEY)
    assert KEY not in json.dumps(audit.latest())
    executor = Executor(default_registry(), settings, audit, FakeApprover())
    with pytest.raises(MemoryRefused):
        executor.memory.add_preference(f"use {KEY}", "owner")
    assert isinstance(executor.memory, MemoryStore)
    assert KEY not in repr(executor.web)
    assert redact("tvly-dev-AbCd1234-efgh5678") == "***"


def test_the_key_is_not_in_what_is_sent_to_the_model(tmp_path):
    import httpx2

    bodies = []

    def answer(request):
        bodies.append(request.content.decode())
        message = {"role": "assistant", "content": "hello"}
        return httpx2.Response(
            200,
            json={
                "id": "1",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            },
        )

    settings = Settings(groq_api_key="gsk_unused0000000000", tavily_api_key=KEY)
    llm = LLM(settings, transport=httpx2.MockTransport(answer))
    llm.chat([{"role": "user", "content": f"a result said {KEY}"}], [])
    assert bodies and KEY not in bodies[0] and "a result said ***" in bodies[0]


def test_info_says_only_whether_there_is_a_key(monkeypatch, capsys):
    assert main(["info", "--json"]) == 0
    config = json.loads(capsys.readouterr().out)["config"]
    assert config["tavily_api_key"] == "not set" and config["web_search"] is True
    monkeypatch.setenv("GHOST_TAVILY_API_KEY", KEY)
    from ghost.config import get_settings

    get_settings.cache_clear()
    assert main(["info"]) == 0
    out, err = capsys.readouterr()
    assert "Tavily key set" in out and KEY not in out + err


# --- Tavily against a local fake ----------------------------------------------------------------


class Tavily:
    """A local server that answers as the test says and records what it was sent."""

    def __init__(self, status=200, body=b"", headers=(), delay=0.0):
        self.requests, self.release = [], threading.Event()
        self.on_request = lambda: None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                outer.requests.append((self.path, dict(self.headers), self.rfile.read(length)))
                outer.on_request()
                if delay:
                    outer.release.wait(delay)
                try:
                    self.send_response(status)
                    for name, value in headers:
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def hits(*items):
    return json.dumps({"query": "q", "results": list(items), "usage": {"credits": 1}}).encode()


@pytest.fixture
def tavily(monkeypatch, loopback):
    def start(**kw):
        server = Tavily(**kw)
        monkeypatch.setattr(
            web_mod,
            "_tavily_connection",
            lambda: HTTPConnection("127.0.0.1", server.server.server_port, timeout=10),
        )
        return server

    return start


def never():
    pass


def test_tavily_is_asked_for_a_basic_search_with_the_key_in_the_header(tavily):
    body = hits({"title": "t", "url": "https://x.example/", "content": "c", "score": 0.9})
    with tavily(body=body) as server:
        assert web_mod.search(KEY, "agents", never) == [
            {"title": "t", "url": "https://x.example/", "extract": "c"}
        ]
    ((path, headers, sent),) = server.requests
    assert path == "/search" and headers["Authorization"] == f"Bearer {KEY}"
    assert json.loads(sent) == {
        "query": "agents",
        "search_depth": "basic",
        "auto_parameters": False,
        "max_results": 5,
    }


def test_the_real_connection_is_https_to_the_fixed_host_without_a_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    conn = web_mod._tavily_connection()
    assert type(conn).__name__ == "HTTPSConnection"
    assert (conn.host, conn.port, conn._tunnel_host) == ("api.tavily.com", 443, None)


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"status": 302, "headers": [("Location", "/elsewhere")]}, "HTTP 302"),
        ({"status": 401}, "refused the key"),
        ({"status": 429}, "limit is reached"),
        ({"status": 432}, "limit is reached"),
        ({"status": 500}, "HTTP 500"),
        ({"body": b"<html>no</html>"}, "unexpected shape"),
        ({"body": b'{"results": [{"url": 1}]}'}, "unexpected shape"),
        ({"body": b'{"answer": "x"}'}, "unexpected shape"),
        ({"body": hits() + b" " * (1 << 20)}, "larger than 1 MiB"),
    ],
)
def test_a_bad_tavily_answer_is_a_plain_error(tavily, kw, message):
    with tavily(**kw) as server, pytest.raises(ToolError) as error:
        web_mod.search(KEY, "agents", never)
    assert message in str(error.value) and KEY not in str(error.value)
    assert len(server.requests) == 1  # no redirect was followed, nothing was retried


def test_a_tavily_that_does_not_answer_is_given_up_on(tavily, monkeypatch):
    monkeypatch.setattr(web_mod, "TIMEOUT_S", 1.0)
    with tavily(delay=60.0), pytest.raises(ToolError, match="did not answer within"):
        web_mod.search(KEY, "agents", never)


def test_a_key_that_cannot_be_a_header_is_not_quoted_in_the_error(tavily):
    with tavily(body=hits()), pytest.raises(ToolError) as error:
        web_mod.search("secret-part\r\nX: y", "agents", never)
    assert "secret-part" not in str(error.value)


def test_stop_during_a_tavily_search(tmp_path, tavily):
    with tavily(delay=60.0) as server:
        env = make_env(
            tmp_path, desktop_apps=(), agent_tools=AGENT_TOOLS, settings_kw={"tavily_api_key": KEY}
        )
        server.on_request = env.cancel.cancel
        started = time.monotonic()
        obs = search(env)
    assert obs.status == "cancelled" and time.monotonic() - started < 10
    assert env.rows()[-1]["status"] == "cancelled"


def test_an_error_does_not_fall_back_to_the_other_service(tmp_path, tavily, monkeypatch):
    monkeypatch.setattr(web_mod, "_duckduckgo", lambda *a: pytest.fail("the other service"))
    with tavily(status=401):
        env = make_env(
            tmp_path, desktop_apps=(), agent_tools=AGENT_TOOLS, settings_kw={"tavily_api_key": KEY}
        )
        obs = search(env)
    assert obs.status == "error" and KEY not in obs.error + json.dumps(env.rows())


# --- DuckDuckGo through ddgs ---------------------------------------------------------------------


@pytest.fixture
def wire(monkeypatch):
    """The real `FilterProxy` with Ghost's own host list, but with a fake resolver and a
    connector that reaches nothing: what was looked up and dialled is recorded."""
    seen: dict = {"hosts": [], "dialled": [], "proxies": []}

    def resolver(host):
        seen["hosts"].append(host)
        return ["93.184.216.34"]

    def connector(address, port, timeout):
        seen["dialled"].append(address)
        raise OSError("no network in tests")

    make = partial(FilterProxy, resolver=resolver, connector=connector)

    def proxy(**kw):
        seen["proxies"].append(make(**kw))
        return seen["proxies"][-1]

    monkeypatch.setattr(web_mod, "FilterProxy", proxy)
    return seen


def test_ddgs_reaches_only_the_one_host_and_the_proxy_is_stopped(wire):
    with pytest.raises(ToolError, match="DuckDuckGo gave no results"):
        web_mod.search("", "agentic commerce", never)
    assert set(wire["hosts"]) == {"html.duckduckgo.com"} and wire["dialled"]
    (proxy,) = wire["proxies"]
    assert proxy._server is None  # stopped, although the search failed


def test_with_the_engine_missing_no_other_host_is_reached(wire, monkeypatch):
    """`ddgs` then uses every engine it has. The proxy is what stops it."""
    monkeypatch.delitem(ENGINES["text"], "duckduckgo")
    with pytest.raises(ToolError):
        web_mod.search("", "agentic commerce", never)
    assert wire["hosts"] == [] and wire["dialled"] == []
    refused = wire["proxies"][0].refusals
    assert refused and all("is not allowed here" in why for why in refused)


def test_the_proxy_variables_have_no_effect(wire, monkeypatch):
    with socket.socket() as trap:
        trap.bind(("127.0.0.1", 0))
        trap.listen()
        trap.settimeout(0.2)
        for name in ("DDGS_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{trap.getsockname()[1]}")
        monkeypatch.setenv("NO_PROXY", "*")
        with pytest.raises(ToolError):
            web_mod.search("", "agentic commerce", never)
        with pytest.raises(TimeoutError):
            trap.accept()
    assert wire["hosts"]  # it went through Ghost's proxy


def test_what_ddgs_returns_is_mapped_and_it_is_asked_for_one_engine(monkeypatch):
    asked = []

    class Fake:
        def __init__(self, proxy=None, timeout=None):
            asked.append(proxy)

        def text(self, query, **kw):
            asked.append((query, kw))
            return [{"title": HIT["title"], "href": HIT["url"], "body": HIT["extract"]}]

    monkeypatch.setattr(ddgs, "DDGS", Fake)
    assert web_mod.search("", "agents", never) == [HIT]
    assert asked[0].startswith("http://127.0.0.1:")
    assert asked[1] == ("agents", {"backend": "duckduckgo", "max_results": 5})


def test_stop_during_a_duckduckgo_search(monkeypatch):
    release = threading.Event()

    class Slow:
        def __init__(self, **kw):
            pass

        def text(self, query, **kw):
            release.wait(30)
            return []

    def stopped():
        raise Interrupted("cancelled")

    monkeypatch.setattr(ddgs, "DDGS", Slow)
    try:
        with pytest.raises(Interrupted):
            web_mod.search("", "agents", stopped)
    finally:
        release.set()


def test_ddgs_is_not_imported_by_info_or_by_a_tavily_search(tmp_path):
    code = """
import sys
from http.client import HTTPConnection
from ghost.__main__ import main
from ghost.tools import default_registry, web
default_registry()
assert main(["info"]) == 0
web._tavily_connection = lambda: HTTPConnection("127.0.0.1", 1, timeout=1)
try:
    web.search("made-up-key", "x", lambda: None)
except Exception as e:
    print(type(e).__name__)
assert not [m for m in sys.modules if m.split(".")[0] in ("ddgs", "primp", "lxml")]
"""
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert "ToolError" in done.stdout


@pytest.mark.usefixtures("loopback")
def test_the_proxy_takes_only_its_host_list(wire):
    proxy = web_mod._proxy()
    port = proxy.start()
    try:
        for target in ("evil.example:443", "html.duckduckgo.com.evil.example:443",
                       "duckduckgo.com:443", "[::1]:443", "html.duckduckgo.com:80"):  # fmt: skip
            with socket.socket() as client:
                client.settimeout(10)
                client.connect(("127.0.0.1", port))
                client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                assert client.recv(100).split()[1] == b"403", target
    finally:
        proxy.stop()
    assert wire["hosts"] == []


def test_a_denial_is_not_taken_as_an_unattended_no(tmp_path):
    env, _ = searching(tmp_path)

    class Absent(FakeApprover):
        def ask(self, request):
            return ApprovalResult(False, request.ops_hash, "timed out", True)

    env.executor.approver = Absent()
    assert search(env).denied_by == "timeout"


# --- A188: after Stop or the time limit nothing is sent ---------------------------------------


@pytest.mark.parametrize("held", ["connect", "request"])
def test_a_search_stopped_before_it_is_sent_is_never_sent(tavily, monkeypatch, held):
    """`connect`: Stop comes while the connection is still being made. `request`: it comes between
    the connection and the send, where `http.client` would reopen a closed connection by itself."""
    reached, release = threading.Event(), threading.Event()
    with tavily(body=hits()) as server:
        make = web_mod._tavily_connection

        def slow():
            conn = make()
            real = getattr(conn, held)

            def wait_then_do(*args, **kw):
                reached.set()
                release.wait(10)
                return real(*args, **kw)

            setattr(conn, held, wait_then_do)
            return conn

        monkeypatch.setattr(web_mod, "_tavily_connection", slow)

        def stop():
            if reached.is_set():
                raise Interrupted("stopped")

        with pytest.raises(Interrupted):
            web_mod.search(KEY, "agents", stop)
        release.set()
        for thread in threading.enumerate():
            if thread.name == "ghost-web-search":
                thread.join(10)
        time.sleep(0.2)  # the server's own thread records what arrives
    assert server.requests == []


@pytest.mark.parametrize("held", ["resolver", "connector"])
def test_a_stopped_proxy_connects_and_relays_nothing(held, loopback):
    ours, theirs = socket.socketpair()
    reached, release, dialled = threading.Event(), threading.Event(), []
    far, near = socket.socketpair()

    def wait(name):
        if held == name:
            reached.set()
            release.wait(10)

    def resolver(host):
        wait("resolver")
        return ["93.184.216.34"]

    def connector(address, port, timeout):
        dialled.append(address)
        wait("connector")
        return near

    proxy = FilterProxy(resolver=resolver, connector=connector)
    theirs.sendall(b"CONNECT html.duckduckgo.com:443 HTTP/1.1\r\n\r\nsecret bytes")
    # served directly: a connection the server accepted but `stop()` did not see yet
    proxy._track = lambda sock: None
    thread = threading.Thread(target=proxy._serve, args=(ours,), daemon=True)
    thread.start()
    assert reached.wait(10)
    proxy.stop()
    release.set()
    thread.join(10)
    theirs.settimeout(5)
    assert theirs.recv(100) == b""  # no "200 Connection Established"
    if held == "resolver":
        assert dialled == []
    else:
        far.settimeout(5)
        assert far.recv(100) == b""  # closed, and the early bytes never reached it
    for sock in (theirs, far, near):
        sock.close()


# --- A189: a search no prompt showed is printed whole by the host -----------------------------

LONG = "agentic commerce " * 11 + "ENDS-HERE!!!!"  # 200 characters
ESCAPED = '{"query": "' + "".join(f"\\u{ord(c):04x}" for c in "hidden words") + '"}'
NOTICE = "web search, not asked again, sending to DuckDuckGo (html.duckduckgo.com): "


def _check_shown(out: str, result) -> None:
    assert len(LONG) == 200
    notices = [line for line in out.splitlines() if line.startswith(NOTICE)]
    assert notices == [NOTICE + LONG, NOTICE + "hidden words"]  # not the first: it was asked
    args = [a.args for a in result.actions]
    assert args[1:] == [json.dumps({"query": LONG}), '{"query": "hidden words"}']


def test_an_unasked_search_is_shown_whole_before_it_is_sent(tmp_path):
    out, printed_first = io.StringIO(), []
    fake = FakeSearch(on_send=lambda q: printed_first.append(f": {q}\n" in out.getvalue()))
    env = make_env(tmp_path, desktop_apps=(), search=fake, agent_tools=AGENT_TOOLS)
    llm = FakeLLM(
        reply(call("web__search", {"query": "first"})),
        reply(call("web__search", {"query": LONG})),
        reply(call("web__search", ESCAPED)),
        reply(finish("done", "found", [1])),
    )
    result = run_task("research", llm, env.executor, env.registry, out=out)
    _check_shown(out.getvalue(), result)
    assert printed_first == [False, True, True]
    for line in out.getvalue().splitlines():
        if line.startswith("[2]"):
            assert line.endswith(json.dumps({"query": LONG}))


def test_a_box_that_never_says_anything_cannot_hide_a_search(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module, "MAX_SAYS", 0)

    def script(c):
        c.begin()
        for n, args in enumerate(({"query": "first"}, {"query": LONG}, ESCAPED), 1):
            held = c.prepare("web.search", args, n)
            if held["asks"]:
                c.ask(held["token"])
            c.commit(held["token"])
        c.finish("done", "found", evidence=[])

    env, fake = searching(tmp_path)
    out = io.StringIO()
    result = run_task_boxed(
        lambda task_id: ScriptedBox(script), "research", FakeLLM(), env.executor, env.registry,
        LIMITS, out=out,
    )  # fmt: skip
    assert len(fake.queries) == 3
    _check_shown(out.getvalue(), result)


# --- A190: letters that show as nothing -------------------------------------------------------


@pytest.mark.parametrize(
    "blank",
    ["\u3164", "\u115f", "\u1160", "\uffa0", "\u2800", "\u17b4", "\u17b5", "\u034f"]
    + [chr(c) for c in range(0x180B, 0x1810)],
)
def test_a_character_that_looks_blank_is_refused(blank):
    with pytest.raises(ValidationError):
        web_mod.SearchArgs(query=f"news{blank}today")


@pytest.mark.parametrize(
    "query",
    ["हिन्दी में समाचार", "أخبار التجارة اليوم", "今天的新闻", "\"agentic commerce\" '2026' “news”"],
)
def test_other_scripts_and_quotes_are_accepted(query):
    assert web_mod.SearchArgs(query=query).query == query


@pytest.mark.parametrize(
    ("kw", "shown"),
    [({}, "DuckDuckGo"), ({"tavily_api_key": KEY}, "Tavily"), ({"web_search": False}, "off")],
)
def test_the_page_is_told_which_search_service_never_the_key(tmp_path, kw, shown):
    summary = summarize(Settings(data_dir=tmp_path, **kw))
    assert summary.web_search == shown and KEY not in summary.model_dump_json()


# --- A191, A196: what Stop leaves behind, over real TLS -----------------------------------------


def _anonymous_tls(server: bool) -> ssl.SSLContext:
    """TLS without a certificate (anonymous key exchange): real encryption, no key file."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("aNULL:@SECLEVEL=0")
    return context


def test_stop_never_sends_the_key_or_the_words_unencrypted(monkeypatch, loopback):
    """Stop comes while the request is being sent. The send is made to happen at the worst
    moment, inside the shutdown, and a relay records what goes over the wire (A191)."""
    reached, go, sent, closed = (threading.Event() for _ in range(4))
    recorded = bytearray()
    server_end, relay_end = socket.socket(), socket.socket()
    for listener in (server_end, relay_end):
        listener.bind(("127.0.0.1", 0))
        listener.listen()

    def serve():
        conn, _ = server_end.accept()
        with contextlib.suppress(OSError), _anonymous_tls(True).wrap_socket(conn, True) as tls:
            while tls.recv(65536):
                pass

    def relay():
        client, _ = relay_end.accept()
        upstream = socket.create_connection(server_end.getsockname())
        other = {client: upstream, upstream: client}
        with contextlib.suppress(OSError), client, upstream:
            while True:
                for sock in select.select([client, upstream], [], [], 10)[0]:
                    data = sock.recv(65536)
                    if not data:
                        return
                    if sock is client:
                        recorded.extend(data)
                    other[sock].sendall(data)

    def relayed():
        try:
            relay()
        finally:
            closed.set()

    for target in (serve, relayed):
        threading.Thread(target=target, daemon=True).start()

    def connection():
        conn = HTTPSConnection(
            "127.0.0.1", relay_end.getsockname()[1], timeout=10, context=_anonymous_tls(False)
        )
        request = conn.request

        def when_told(*args, **kw):
            reached.set()
            go.wait(10)
            try:
                return request(*args, **kw)
            finally:
                sent.set()

        conn.request = when_told
        return conn

    real_shutdown = socket.socket.shutdown

    def shutdown(sock, how):
        if isinstance(sock, ssl.SSLSocket) and not sock.server_side:
            go.set()  # the worker sends now, between whatever `abort` did and the shutdown
            sent.wait(10)
        real_shutdown(sock, how)

    monkeypatch.setattr(web_mod, "_tavily_connection", connection)
    monkeypatch.setattr(socket.socket, "shutdown", shutdown)

    def stop():
        if reached.is_set():
            raise Interrupted("stopped")

    with pytest.raises(Interrupted):
        web_mod.search(KEY, "made up words", stop)
    assert sent.wait(10) and closed.wait(10) and recorded
    for secret in (KEY.encode(), b"made up words", b"Authorization"):
        assert secret not in recorded
    server_end.close()
    relay_end.close()


def test_a_connection_made_after_stop_is_closed_at_once(monkeypatch, loopback):
    reached, release = threading.Event(), threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(10)

    def connection():
        conn = HTTPConnection("127.0.0.1", listener.getsockname()[1], timeout=10)
        connect = conn.connect

        def late():
            reached.set()
            release.wait(10)
            connect()

        conn.connect = late
        keep.append(conn)  # so that no garbage collection closes it for us
        return conn

    keep: list = []
    monkeypatch.setattr(web_mod, "_tavily_connection", connection)

    def stop():
        if reached.is_set():
            raise Interrupted("stopped")

    with pytest.raises(Interrupted):
        web_mod.search(KEY, "agents", stop)
    release.set()
    accepted, _ = listener.accept()
    accepted.settimeout(5)
    assert accepted.recv(100) == b""  # closed, with nothing sent
    accepted.close()
    listener.close()


# --- A195: the largest results with everything switched on ---------------------------------------


@pytest.mark.parametrize(("address", "kept"), [(100, 10), (300, 6)])
def test_two_of_the_largest_results_fit_one_request_with_everything_on(tmp_path, address, kept):
    """Titles, extracts and queries of the largest size. With ordinary addresses every one stays;
    with the longest, the newest result keeps all five and the older one as many as fit."""
    settings = Settings(data_dir=tmp_path, browser=True, vision=True, desktop_apps=["notepad"])
    registry = default_registry()
    names = agent_tool_names(registry, settings)
    tools, _ = build_tools([registry.get(n) for n in sorted(names)])
    # a made-up folder of fixed length: the size must not depend on the machine
    folder = Path("C:/Users/someone/Documents")
    system = system_prompt([folder], settings.desktop_apps, True, False, True, (), True, True)
    earlier = earlier_record(["- request: " + "e" * 2000])
    history = History.start(system, "t" * 200, earlier)
    for n in range(2):
        query = "q" * 200
        history.add(assistant_message("", [(f"c{n}", "web__search", json.dumps({"q": query}))]))
        urls = [f"https://s{n}.example/{i}/".ljust(address, "u") for i in range(5)]
        hits = [{"title": "T" * 150, "url": url, "extract": "x" * 700} for url in urls]
        data = {"query": query, "service": "DuckDuckGo (html.duckduckgo.com)", "results": hits}
        result = Observation(ok=True, tool="web.search", status="ok", data=data, audit_id=n + 1)
        history.answer_observation(f"c{n}", "web__search", result)
        assert history.fit(tools, LIMITS.input_tokens), n
        assert estimate_tokens(history.messages, tools) <= LIMITS.input_tokens
        sent = json.dumps(history.messages)
        assert all(url in sent for url in urls), n  # the newest keeps every address
    older = sum(f"https://s0.example/{i}/" in sent for i in range(5))
    assert older + 5 >= kept, older
