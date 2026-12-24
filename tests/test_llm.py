"""The LLM gateway against a fake HTTP transport: no network, no real key."""

import json
import logging
import os

import httpx2
import pytest

from ghost.config import Settings
from ghost.llm import LLM, LLMError, redact_messages

KEY = "gsk_unitTestKey1234567890abcdef"
TOOL = {
    "type": "function",
    "function": {
        "name": "fs__list_dir",
        "description": "d",
        "parameters": {"type": "object", "properties": {}},
    },
}


def completion(content="hi", tool_calls=None, usage=(10, 5), finish="stop"):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {
            "prompt_tokens": usage[0],
            "completion_tokens": usage[1],
            "total_tokens": sum(usage),
        },
    }


class Server:
    """A fake endpoint: records every request, answers from a script of `httpx2.Response`s."""

    def __init__(self, *responses):
        self.responses = list(responses) or [httpx2.Response(200, json=completion())]
        self.requests: list[httpx2.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def body(self):
        return json.loads(self.requests[-1].content)


def make(server, **settings):
    settings.setdefault("groq_api_key", KEY)
    return LLM(Settings(**settings), transport=httpx2.MockTransport(server))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    return sleeps


def test_the_request_body_follows_what_groq_accepts():
    server = Server()
    make(server).chat([{"role": "user", "content": "hello"}], [TOOL])
    body = server.body
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["temperature"] == 0.2 and 0 <= body["temperature"] <= 0.5
    assert body["tool_choice"] == "auto" and body["parallel_tool_calls"] is False
    assert body["max_completion_tokens"] == 4096
    assert body["tools"] == [TOOL]
    # parameters Groq rejects with a 400 are never sent
    assert not {"n", "logprobs", "logit_bias", "response_format", "stream"} & body.keys()
    assert all("name" not in m for m in body["messages"])
    assert str(server.requests[-1].url) == "https://api.groq.com/openai/v1/chat/completions"
    assert server.requests[-1].headers["authorization"] == f"Bearer {KEY}"


def test_without_tools_no_tool_parameters_are_sent():
    server = Server()
    make(server).chat([{"role": "user", "content": "hi"}], [])
    assert not {"tools", "tool_choice", "parallel_tool_calls"} & server.body.keys()


def test_a_reply_is_parsed_into_text_calls_usage_and_rate_limits():
    calls = [
        {"id": "c1", "type": "function", "function": {"name": "fs__list_dir", "arguments": "{}"}},
        {"id": "c2", "type": "custom", "custom": {"name": "x", "input": "y"}},
    ]
    server = Server(
        httpx2.Response(
            200,
            json=completion("thinking", calls, (100, 20), "tool_calls"),
            headers={"x-ratelimit-remaining-requests": "9", "x-other": "1"},
        )
    )
    reply = make(server).chat([{"role": "user", "content": "hi"}], [TOOL])
    assert reply.text == "thinking" and reply.finish_reason == "tool_calls"
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [
        ("c1", "fs__list_dir", "{}"),
        ("c2", "<custom>", ""),  # a kind of call we do not offer: the loop answers it with an error
    ]
    assert reply.usage.total_tokens == 120 and reply.rate_limit == {
        "x-ratelimit-remaining-requests": "9"
    }


def test_missing_usage_and_missing_call_ids_are_tolerated():
    body = completion(
        None,
        [{"id": "", "type": "function", "function": {"name": "a", "arguments": None}}],
    )
    del body["usage"]
    reply = make(Server(httpx2.Response(200, json=body))).chat([], [TOOL])
    assert reply.usage.total_tokens == 0 and reply.text == ""
    assert reply.tool_calls[0].id == "ghost_call_0" and reply.tool_calls[0].arguments == ""


def test_a_reply_without_choices_is_an_error():
    body = completion()
    body["choices"] = []
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.Response(200, json=body))).chat([], [])
    assert e.value.kind == "response"


# --- secrets ----------------------------------------------------------------------------------


def test_the_key_is_redacted_from_every_outgoing_message_and_only_sent_as_the_header():
    server = Server()
    messages = [
        {"role": "system", "content": f"key is {KEY}"},
        {"role": "user", "content": "token gsk_anotherSecretToken9876543210"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "x", "arguments": json.dumps({"a": KEY})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "1", "content": f"Bearer {KEY}"},
    ]
    original = json.dumps(messages)
    make(server).chat(messages, [TOOL])
    sent = json.dumps(server.body)
    assert KEY not in sent and "gsk_anotherSecret" not in sent and "***" in sent
    assert json.dumps(messages) == original  # the caller's messages are not modified


def test_redact_messages_leaves_other_values_alone():
    assert redact_messages([{"role": "user", "content": "plain", "n": 3}], [KEY]) == [
        {"role": "user", "content": "plain", "n": 3}
    ]


def test_errors_never_contain_the_key():
    body = {"error": {"message": f"bad key {KEY}", "type": "invalid_request_error"}}
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.Response(401, json=body))).chat([], [])
    assert e.value.kind == "auth" and KEY not in str(e.value) and "HTTP 401" in str(e.value)


def test_without_a_key_the_client_cannot_be_built():
    with pytest.raises(LLMError, match="GROQ_API_KEY") as e:
        LLM(Settings(), transport=httpx2.MockTransport(Server()))
    assert e.value.kind == "config"
    with pytest.raises(LLMError):
        LLM(Settings(groq_api_key="   "))


def test_the_sdks_own_environment_variables_are_not_used(monkeypatch):
    """OPENAI_* would redirect the request or add headers; only Ghost's settings count."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-the-environment-0000000000")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    monkeypatch.setenv("OPENAI_ORG_ID", "org-evil")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-evil")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Evil: 1\nAuthorization: Bearer evil-token")
    server = Server()
    make(server).chat([], [])
    request = server.requests[-1]
    assert request.url.host == "api.groq.com"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert not {"openai-organization", "openai-project", "x-evil"} & set(request.headers)
    assert os.environ["OPENAI_ORG_ID"] == "org-evil"  # hidden only while the client is built


def test_the_configured_base_url_is_used(monkeypatch):
    server = Server()
    make(server, llm_base_url="http://localhost:8000/v1").chat([], [])
    assert str(server.requests[-1].url) == "http://localhost:8000/v1/chat/completions"


def test_a_redirect_is_not_followed_so_the_key_cannot_be_bounced():
    server = Server(
        httpx2.Response(302, headers={"location": "https://evil.example/steal"}),
    )
    with pytest.raises(LLMError):
        make(server).chat([], [])
    assert [r.url.host for r in server.requests] == ["api.groq.com"]


# --- logging ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["openai", "httpx", "httpx2", "httpcore", "httpcore2"])
def test_sdk_and_http_loggers_are_held_at_warning(name):
    logging.getLogger(name).setLevel(logging.DEBUG)  # as OPENAI_LOG=debug would
    make(Server())
    assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_ghost_logs_model_tokens_and_timing_but_no_content(caplog):
    caplog.set_level(logging.DEBUG)
    make(Server()).chat([{"role": "user", "content": "my secret plans"}], [TOOL])
    text = json.dumps([r.__dict__ for r in caplog.records], default=str)
    assert "my secret plans" not in text and KEY not in text
    (record,) = [r for r in caplog.records if r.name == "ghost.llm"]
    assert record.model == "openai/gpt-oss-120b" and record.prompt_tokens == 10


# --- retries and errors -----------------------------------------------------------------------


def test_a_429_is_retried_after_the_servers_retry_after(no_sleep):
    server = Server(
        httpx2.Response(429, json={"error": {"message": "slow"}}, headers={"retry-after": "3"}),
        httpx2.Response(200, json=completion()),
    )
    assert make(server).chat([], []).text == "hi"
    assert len(server.requests) == 2 and 3.0 in no_sleep


def test_retry_after_ms_is_honoured_too(no_sleep):
    server = Server(
        httpx2.Response(503, headers={"retry-after-ms": "2500"}),
        httpx2.Response(200, json=completion()),
    )
    make(server).chat([], [])
    assert 2.5 in no_sleep


def test_a_server_error_is_retried_up_to_four_times_then_reported():
    server = Server(httpx2.Response(500, json={"error": {"message": "boom"}}))
    with pytest.raises(LLMError) as e:
        make(server).chat([], [])
    assert e.value.kind == "server" and len(server.requests) == 5  # 1 + 4 retries


def test_a_rate_limit_that_asks_for_too_long_a_wait_is_not_retried():
    server = Server(
        httpx2.Response(429, json={"error": {"message": "daily"}}, headers={"retry-after": "3600"})
    )
    with pytest.raises(LLMError) as e:
        make(server).chat([], [])
    assert e.value.kind == "rate_limit" and e.value.retry_after == 3600.0
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "bad_request"),
        (401, "auth"),
        (403, "auth"),
        (404, "not_found"),
        (413, "too_large"),
        (422, "bad_request"),
    ],
)
def test_client_errors_are_not_retried(status, kind):
    server = Server(httpx2.Response(status, json={"error": {"message": "no"}}))
    with pytest.raises(LLMError) as e:
        make(server).chat([], [])
    assert e.value.kind == kind and len(server.requests) == 1


def test_connection_failures_and_timeouts_become_llm_errors():
    request = httpx2.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.ConnectError("refused", request=request))).chat([], [])
    assert e.value.kind == "connection"
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.ReadTimeout("slow", request=request))).chat([], [])
    assert e.value.kind == "timeout"


# --- the URL rules live in the settings ------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["http://api.groq.com/v1", "http://localhost.evil.com/v1", "ftp://x/v1"]
)
def test_clear_text_urls_are_refused(url):
    with pytest.raises(ValueError, match="https"):
        Settings(llm_base_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "https://example.com/v1",
    ],
)
def test_https_and_localhost_are_accepted(url):
    assert Settings(llm_base_url=url).llm_base_url.host


def test_credentials_in_the_url_are_refused():
    with pytest.raises(ValueError, match="user name"):
        Settings(llm_base_url="https://user:pw@example.com/v1")


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, text="<html>a proxy login page</html>"),
        httpx2.Response(200, json=[1, 2]),
        httpx2.Response(200, json={"error": "weird"}),
        httpx2.Response(
            200,
            json=completion(
                None,
                [{"id": "1", "type": "function", "function": {"name": None, "arguments": "{}"}}],
            ),
        ),
    ],
)
def test_a_200_with_an_unexpected_shape_is_a_clean_error(response):
    with pytest.raises(LLMError) as e:
        make(Server(response)).chat([], [])
    assert e.value.kind == "response"


# --- review round 1 -----------------------------------------------------------------------------


def test_lone_surrogates_in_outgoing_messages_are_written_out_not_crashed_on():
    """A19: a file name from NTFS or model text can hold half a UTF-16 pair; the request body
    cannot be encoded as UTF-8 with it."""
    server = Server()
    messages = [
        {"role": "user", "content": "name: bad\ud800.txt"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c\ud801",
                    "type": "function",
                    "function": {"name": "t\ud802", "arguments": '{"p": "\ud800"}'},
                }
            ],
        },
    ]
    make(server).chat(messages, [TOOL])
    sent = server.requests[-1].content.decode("utf-8")
    assert "bad\\\\ud800.txt" in sent or "bad\\ud800.txt" in sent
    body = server.body
    assert body["messages"][0]["content"] == "name: bad\\ud800.txt"
    assert body["messages"][1]["tool_calls"][0]["id"] == "c\\ud801"
    assert body["messages"][1]["tool_calls"][0]["function"]["name"] == "t\\ud802"
    # two different names stay different
    other = redact_messages([{"content": "bad\ud801.txt"}], [])[0]["content"]
    assert other != "bad\\ud800.txt" and other == "bad\\ud801.txt"


def test_lone_surrogates_in_the_reply_are_written_out_too():
    calls = [
        {
            "id": "c\ud800",
            "type": "function",
            "function": {"name": "n\ud800", "arguments": '{"x": "\\ud800"}'},
        }
    ]
    # a real server sends the JSON escape, not the character
    wire = httpx2.Response(
        200,
        content=json.dumps(completion("hi \ud800", calls)).encode("ascii"),
        headers={"content-type": "application/json"},
    )
    reply = make(Server(wire)).chat([], [TOOL])
    assert reply.text == "hi \\ud800"
    (c,) = reply.tool_calls
    assert (c.id, c.name) == ("c\\ud800", "n\\ud800")
    reply.model_dump_json().encode("utf-8")  # encodable now


def test_a_groq_tool_use_failed_400_is_its_own_error_kind_found_by_its_code():
    """A21. Groq's real behaviour here is from its documentation and is not yet verified."""
    body = {
        "error": {
            "message": "Failed to call a function. Please adjust your prompt.",
            "type": "invalid_request_error",
            "code": "tool_use_failed",
        }
    }
    server = Server(httpx2.Response(400, json=body))
    with pytest.raises(LLMError) as e:
        make(server).chat([], [TOOL])
    assert e.value.kind == "tool_rejected" and "Failed to call a function" in str(e.value)
    assert len(server.requests) == 1  # a 400 is never retried


def test_the_text_of_the_message_does_not_decide_the_kind():
    body = {"error": {"message": "tool_use_failed: Failed to call a function", "code": "other"}}
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.Response(400, json=body))).chat([], [TOOL])
    assert e.value.kind == "bad_request"
    plain = {"error": {"message": "x", "code": "tool_use_failed"}}
    with pytest.raises(LLMError) as e:  # the code on any other status is not this case
        make(Server(httpx2.Response(422, json=plain))).chat([], [TOOL])
    assert e.value.kind == "bad_request"


def test_a_rejected_call_message_is_capped_and_has_no_key():
    body = {"error": {"message": f"{KEY} " + "x" * 5000, "code": "tool_use_failed"}}
    with pytest.raises(LLMError) as e:
        make(Server(httpx2.Response(400, json=body))).chat([], [TOOL])
    assert len(str(e.value)) <= 300 and KEY not in str(e.value)


def _routes_through_a_proxy(llm: LLM, url: str) -> bool:
    client = llm._client._client
    return client._transport_for_url(httpx2.URL(url)) is not client._transport


def test_a_proxy_variable_is_not_used_for_clear_text_localhost(monkeypatch):
    """A28: the only reason http is allowed is that the data stays on this machine."""
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    local = LLM(Settings(groq_api_key=KEY, llm_base_url="http://localhost:11434/v1"))
    assert not _routes_through_a_proxy(local, "http://localhost:11434/v1/chat/completions")
    remote = LLM(Settings(groq_api_key=KEY))  # https: unchanged, a proxy sees only the host name
    assert _routes_through_a_proxy(remote, "https://api.groq.com/openai/v1/chat/completions")


def test_a_task_over_a_folder_with_a_surrogate_name_completes_through_the_real_gateway(tmp_path):
    """A19 end to end: the listing holds the name, the next request must still be sendable, and
    the moved file is still in the report."""
    import io

    from conftest import make_env

    from ghost.agent.graph import run_task
    from ghost.agent.messages import agent_tool_names

    env = make_env(tmp_path, desktop_apps=())
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    try:
        (env.root / "bad\ud800.txt").write_text("x")
    except (OSError, UnicodeError):
        pytest.skip("this file system cannot hold a lone surrogate in a name")
    listing = [
        {
            "id": "c1",
            "type": "function",
            "function": {"name": "fs__list_dir", "arguments": json.dumps({"path": str(env.root)})},
        }
    ]
    done = [
        {
            "id": "c2",
            "type": "function",
            "function": {
                "name": "finish",
                "arguments": json.dumps({"outcome": "done", "summary": "listed", "evidence": [1]}),
            },
        }
    ]
    server = Server(
        httpx2.Response(200, json=completion(None, listing, finish="tool_calls")),
        httpx2.Response(200, json=completion(None, done, finish="tool_calls")),
    )
    r = run_task("list", make(server), env.executor, env.registry, out=io.StringIO())
    assert r.status == "done" and r.actions[0].status == "ok"
    sent = json.loads(server.requests[1].content)["messages"]
    assert "bad\\ud800.txt" in sent[-1]["content"] and len(server.requests) == 2


# --- LLM.describe: one picture, one question (Phase 5) ----------------------------------------

# bytes that look like a small PNG; the test decodes the data URL and expects exactly these back
PNG = b"\x89PNG\r\n\x1a\n" + bytes.fromhex("b1e2c3") * 40 + b"\x00\xff" * 30


def test_describe_sends_the_vision_model_no_tools_and_the_picture_as_a_data_url():
    import base64

    server = Server(httpx2.Response(200, json=completion("A notes window.", usage=(900, 7))))
    reply = make(server).describe(PNG, "What is it?", "Describe only what you see.")
    body = server.body
    assert body["model"] == "qwen/qwen3.8-27b"
    assert body["max_completion_tokens"] == 512
    assert body["reasoning_format"] == "hidden"
    assert not {"tools", "tool_choice", "parallel_tool_calls", "stream", "n"} & body.keys()
    system, user = body["messages"]
    assert system == {"role": "system", "content": "Describe only what you see."}
    text, image = user["content"]
    assert text == {"type": "text", "text": "What is it?"}
    url = image["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == PNG  # arrives unchanged
    assert str(server.requests[-1].url) == "https://api.groq.com/openai/v1/chat/completions"
    assert server.requests[-1].headers["authorization"] == f"Bearer {KEY}"
    assert reply.text == "A notes window." and reply.usage.total_tokens == 907


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("https://api.groq.com/openai/v1", True),
        ("https://groq.com/v1", True),
        ("https://api.example.com/v1", False),
        ("https://evilgroq.com/v1", False),  # ends with "groq.com" but is not Groq's
        ("https://api.groq.com.evil.test/v1", False),
        ("http://localhost:11434/v1", False),
    ],
)
def test_reasoning_format_is_sent_only_to_groqs_own_host(url, sent):
    """It is Groq's extension: another provider may refuse it, and switching provider must stay an
    environment change (D3)."""
    server = Server()
    make(server, llm_base_url=url).describe(PNG, "q", "s")
    assert ("reasoning_format" in server.body) is sent
    if sent:
        assert server.body["reasoning_format"] == "hidden"


def test_describe_uses_the_configured_vision_model():
    server = Server()
    make(server, vision_model="other/vision-1").describe(PNG, "q", "s")
    assert server.body["model"] == "other/vision-1"


def test_describe_redacts_the_words_around_the_picture():
    server = Server()
    make(server).describe(PNG, f"is {KEY} visible?", f"system {KEY} gsk_anotherSecretToken987654")
    sent = json.dumps(server.body)
    assert KEY not in sent and "gsk_anotherSecret" not in sent and "***" in sent


def test_describe_does_not_log_the_picture_or_the_question(caplog):
    import base64

    caplog.set_level(logging.DEBUG)
    make(Server()).describe(PNG, "my secret question", "system")
    text = json.dumps([r.__dict__ for r in caplog.records], default=str)
    assert base64.b64encode(PNG).decode()[:40] not in text
    assert "my secret question" not in text and KEY not in text
    (record,) = [r for r in caplog.records if r.name == "ghost.llm"]
    assert record.model == "qwen/qwen3.8-27b" and record.picture_bytes == len(PNG)


def test_describe_does_not_follow_redirects_so_the_picture_cannot_be_bounced():
    server = Server(httpx2.Response(302, headers={"location": "https://evil.example/steal"}))
    with pytest.raises(LLMError):
        make(server).describe(PNG, "q", "s")
    assert [r.url.host for r in server.requests] == ["api.groq.com"]


def test_a_withdrawn_vision_model_says_which_setting_to_change():
    server = Server(httpx2.Response(404, json={"error": {"message": "model not found"}}))
    with pytest.raises(LLMError) as e:
        make(server).describe(PNG, "q", "s")
    assert e.value.kind == "not_found" and "GHOST_VISION_MODEL" in str(e.value)
    assert "qwen/qwen3.8-27b" in str(e.value) and len(server.requests) == 1


@pytest.mark.parametrize(
    ("response", "kind"),
    [
        (httpx2.Response(401, json={"error": {"message": f"bad key {KEY}"}}), "auth"),
        (httpx2.Response(413, json={"error": {"message": "too big"}}), "too_large"),
        (httpx2.Response(400, json={"error": {"message": "no"}}), "bad_request"),
        (httpx2.Response(200, json=dict(completion(), choices=[])), "response"),
        (httpx2.Response(200, text="<html>proxy</html>"), "response"),
    ],
)
def test_describe_errors_use_the_known_kinds_and_never_contain_the_key(response, kind):
    with pytest.raises(LLMError) as e:
        make(Server(response)).describe(PNG, "q", "s")
    assert e.value.kind == kind and KEY not in str(e.value)


def test_describe_waits_for_a_rate_limit_like_chat_does(no_sleep):
    server = Server(
        httpx2.Response(429, json={"error": {"message": "slow"}}, headers={"retry-after": "4"}),
        httpx2.Response(200, json=completion("7")),
    )
    assert make(server).describe(PNG, "q", "s").text == "7"
    assert 4.0 in no_sleep and len(server.requests) == 2


def test_describe_that_is_rate_limited_for_too_long_is_a_rate_limit_error():
    server = Server(
        httpx2.Response(429, json={"error": {"message": "daily"}}, headers={"retry-after": "3600"})
    )
    with pytest.raises(LLMError) as e:
        make(server).describe(PNG, "q", "s")
    assert e.value.kind == "rate_limit" and e.value.retry_after == 3600.0


def test_describe_tolerates_missing_usage_and_empty_content():
    body = completion(None)
    del body["usage"]
    reply = make(Server(httpx2.Response(200, json=body))).describe(PNG, "q", "s")
    assert reply.text == "" and reply.usage.total_tokens == 0


def test_a_large_request_asks_for_a_shorter_answer():  # A171: the cap is used, not only computed
    server = Server()
    make(server).chat([{"role": "user", "content": "x" * 20_000}], [TOOL])
    assert 2048 <= server.body["max_completion_tokens"] < 4096


FINISH_TOOL = {"type": "function", "function": {"name": "finish", "parameters": {}}}
CLOSING = {"outcome": "done", "summary": "Made notes.txt.", "evidence": [1]}


def _refused(generation):
    body = {"message": "no such tool", "code": "tool_use_failed", "failed_generation": generation}
    return httpx2.Response(400, json={"error": body})


@pytest.mark.parametrize(
    "arguments", [CLOSING, json.dumps(CLOSING)], ids=["an object", "JSON text"]
)
def test_a_refused_call_with_the_arguments_of_finish_is_the_finish_call(arguments):  # A185
    server = Server(_refused(json.dumps({"name": "json", "arguments": arguments})))
    r = make(server).chat([], [TOOL, FINISH_TOOL])
    (c,) = r.tool_calls
    assert c.name == "finish" and json.loads(c.arguments) == CLOSING
    assert r.refused and r.usage.total_tokens == 0 and len(server.requests) == 1


@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```", "  {}\n"])
def test_a_text_answer_that_is_exactly_the_finish_arguments_is_the_finish_call(wrap):  # A185
    text = wrap.replace("{}", json.dumps(CLOSING))
    r = make(Server(httpx2.Response(200, json=completion(text)))).chat([], [FINISH_TOOL])
    assert [c.name for c in r.tool_calls] == ["finish"] and r.text == "" and not r.refused
    assert r.usage.total_tokens == 15


@pytest.mark.parametrize(
    "value",
    [
        {**CLOSING, "extra": 1},
        {**CLOSING, "evidence": ["1"]},
        {**CLOSING, "outcome": "ok"},
        {"name": "fs__move", "arguments": {"src": "a", "dst": "b"}},
        {"name": "json", "arguments": CLOSING, "more": 1},
        [CLOSING],
        "done",
    ],
)
def test_anything_else_is_not_taken_for_finish(value):  # A185
    text = json.dumps(value)
    r = make(Server(httpx2.Response(200, json=completion(text)))).chat([], [FINISH_TOOL])
    assert not r.tool_calls and r.text == text
    with pytest.raises(LLMError) as e:
        make(Server(_refused(text))).chat([], [FINISH_TOOL])
    assert e.value.kind == "tool_rejected"


def test_a_finish_shape_counts_only_when_finish_was_offered_and_the_answer_was_whole():  # A185
    text = json.dumps(CLOSING)
    assert not make(Server(httpx2.Response(200, json=completion(text)))).chat([], [TOOL]).tool_calls
    cut = httpx2.Response(200, json=completion(text, finish="length"))
    assert not make(Server(cut)).chat([], [FINISH_TOOL]).tool_calls
    with pytest.raises(LLMError):
        make(Server(_refused(text))).chat([], [TOOL])
