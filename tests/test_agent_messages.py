"""Tool mapping, which tools are offered, how results are shown to the model, and the
`ghost llm-check` probe (with a scripted model)."""

import io
import json
from pathlib import Path

import pytest
from fake_llm import FakeLLM, api_error, call, reply
from pydantic import ValidationError

from ghost.agent.check import run_check
from ghost.agent.messages import (
    FINISH,
    History,
    agent_tool_names,
    build_tools,
    estimate_tokens,
    model_name,
    observation_content,
    system_prompt,
)
from ghost.agent.record import Limits
from ghost.config import Settings
from ghost.tools import default_registry, many_files
from ghost.tools.base import Observation, RiskTier, Tool, ToolArgs, ToolRegistry

registry = default_registry()


def test_dots_become_double_underscores_and_names_are_valid_function_names():
    import re

    assert model_name("fs.move_batch") == "fs__move_batch"
    names, _ = build_tools(
        [registry.get(n) for n in agent_tool_names(registry, Settings(desktop_apps=["notes"]))]
    )
    for spec in names:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", spec["function"]["name"])


def test_the_schemas_leave_out_what_the_validator_enforces_anyway():
    specs, _ = build_tools(registry.all())
    for spec in specs:
        params = spec["function"]["parameters"]
        # kept only where a tool has no arguments at all: the model invents one there (A228)
        assert ("additionalProperties" in json.dumps(params)) == (params["properties"] == {}), spec
    with pytest.raises(ValidationError):
        registry.get("sys.info").args_model.model_validate({"": {}})
    with pytest.raises(ValidationError):  # still refused, by the model class
        registry.get("fs.move").args_model.model_validate({"src": "a", "dst": "b", "force": True})


def test_build_tools_maps_back_and_adds_finish_with_its_schema():
    specs, by_model = build_tools([registry.get("fs.move"), registry.get("sys.info")])
    assert by_model == {"fs__move": "fs.move", "sys__info": "sys.info"}
    finish_spec = specs[-1]["function"]
    assert finish_spec["name"] == FINISH
    props = finish_spec["parameters"]["properties"]
    assert props["outcome"]["enum"] == ["done", "failed", "needs_user"] and "evidence" in props


def test_the_nested_schema_is_written_out_without_references():
    (spec, *_), _ = build_tools([registry.get("fs.move_batch")])
    moves = spec["function"]["parameters"]["properties"]["moves"]
    assert moves["items"]["required"] == ["src", "dst"]
    assert "$" not in json.dumps(spec)


def test_a_name_clash_after_mapping_is_an_error():
    class A(ToolArgs):
        pass

    r = ToolRegistry()
    r.register(Tool("a.b", "d", A, RiskTier.R0, lambda a, c: {}))
    r.register(Tool("a__b", "d", A, RiskTier.R0, lambda a, c: {}))
    with pytest.raises(ValueError, match="clash"):
        build_tools(r.all())


def test_desktop_tools_are_offered_only_with_listed_apps_and_never_the_screenshot():
    without = agent_tool_names(registry, Settings())
    assert without == {
        "sys.info", "fs.list_dir", "fs.find_files", "fs.file_info", "fs.read_text",
        "fs.make_dir", "fs.move", "fs.move_batch", "fs.write_text", "fs.overwrite_text",
        "fs.move_by_rule", "fs.join_files", "fs.trash",
        "memory.remember", "memory.search",  # memory is on by default (D50, Phase 7)
    }  # fmt: skip
    with_apps = agent_tool_names(registry, Settings(desktop_apps=["notes"]))
    assert "desktop.ui_tree" in with_apps and "desktop.type_text" in with_apps
    assert "desktop.screenshot" not in with_apps


def test_a_tool_family_that_has_not_opted_in_is_not_offered():
    class A(ToolArgs):
        pass

    r = ToolRegistry()
    r.register(Tool("browser.open", "d", A, RiskTier.R0, lambda a, c: {}))
    assert agent_tool_names(r, Settings()) == frozenset()


def test_the_system_prompt_names_the_folders_and_the_apps_and_escapes_them():
    text = system_prompt([Path("C:/scratch")], ["notepad"])
    assert "C:" in text and "scratch" in text and "notepad" in text and "DATA" in text
    assert "\x1b" not in system_prompt([Path("C:/a\x1bb")], [])
    assert "desktop" not in system_prompt([Path("C:/x")], [])


def obs(**kw):
    base = {"ok": True, "tool": "fs.list_dir", "status": "ok", "audit_id": 4}
    return Observation(**(base | kw))


def test_a_small_result_is_compact_json_with_the_data_labelled_untrusted():
    body = json.loads(
        observation_content("fs__list_dir", obs(data={"entries": ["a"]}, verified=True))
    )
    assert body == {
        "tool": "fs__list_dir",
        "ok": True,
        "status": "ok",
        "verified": True,
        "audit_id": 4,
        "untrusted_data": {"entries": ["a"]},
    }


def test_a_failure_carries_the_error_and_who_denied():
    body = json.loads(
        observation_content(
            "x",
            obs(ok=False, status="denied", error="denied: nope", denied_by="user", audit_id=None),
        )
    )
    assert body["error"] == "denied: nope" and body["denied_by"] == "user"
    assert "audit_id" not in body and "verified" not in body


def test_a_big_result_becomes_a_valid_excerpt_within_the_cap():
    big = obs(data={"text": "é" * 20_000})
    content = observation_content("fs__read_text", big)
    assert len(content) <= 6000
    body = json.loads(content)
    assert body["truncated"] is True and body["untrusted_data_excerpt"].startswith('{"text":"é')
    assert body["audit_id"] == 4 and "untrusted_data" not in body
    assert len(observation_content("x", big, 1500)) <= 1500


def test_history_keeps_system_task_and_newest_results_and_reports_when_it_cannot_fit():
    h = History.start("SYSTEM", "TASK")
    for i in range(5):
        call_ = {"id": str(i), "type": "function", "function": {"name": "t", "arguments": "{}"}}
        h.add({"role": "assistant", "content": None, "tool_calls": [call_]})
        h.answer_observation(str(i), "t", obs(data={"x": "y" * 3000}, audit_id=i))
    before = estimate_tokens(h.messages, [])
    assert h.fit([], before + 1) and estimate_tokens(h.messages, []) == before  # nothing to do
    assert h.fit([], 2200)
    tool_contents = [m["content"] for m in h.messages if m["role"] == "tool"]
    assert [c.startswith("[older result removed") for c in tool_contents] == [
        True,
        True,
        True,
        False,
        False,
    ]
    assert h.messages[0]["content"] == "SYSTEM" and h.messages[1]["content"] == "TASK"
    assert not h.fit([], 100)  # even the newest cannot be cut that far


# --- ghost llm-check ---------------------------------------------------------------------


def valid_call():
    moves = {"moves": [{"src": "C:/scratch/a.txt", "dst": "C:/scratch/b.txt"}]}
    return call("fs__move_batch", moves, id="c1")


def test_the_check_passes_when_the_model_calls_the_nested_tool_and_takes_the_result():
    out = io.StringIO()
    second = reply(text="done")
    second.rate_limit = {"x-ratelimit-remaining-requests": "98"}
    llm = FakeLLM(reply(valid_call()), second)
    assert run_check(llm, registry, out) is True
    text = out.getvalue()
    assert text.count("PASS") == 3 and "x-ratelimit-remaining-requests: 98" in text
    # the second request carries our made-up result for the call, as a tool message
    assert [m["role"] for m in llm.seen[1][-2:]] == ["assistant", "tool"]
    assert llm.seen[1][-1]["tool_call_id"] == "c1"
    assert "items" in llm.tools_seen[0][0]["function"]["parameters"]["properties"]["moves"]


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ([reply(text="I would move the file")], "did not call"),
        ([reply(call("fs__move_batch", {"moves": "nope"}))], "does not match our schema"),
        ([reply(call("fs__move_batch", "{broken"))], "does not match our schema"),
        ([api_error("auth", "HTTP 401: bad key")], "request 1 failed (auth)"),
        ([reply(valid_call()), api_error("bad_request", "HTTP 400: tool message")], "refused"),
    ],
)
def test_the_check_fails_with_a_reason(script, message):
    out = io.StringIO()
    assert run_check(FakeLLM(*script), registry, out) is False
    assert "FAIL" in out.getvalue() and message in out.getvalue()


def test_limits_are_the_documented_constants():
    from ghost.agent.record import LIMITS

    assert (
        Limits(
            model_calls=15,
            failed_in_a_row=3,
            same_call=3,
            seconds=600.0,
            tokens=60_000,
            input_tokens=5_000,
        )
        == LIMITS
    )


# --- review round 1 (A21, A29) --------------------------------------------------------------


def test_echoed_function_names_are_valid_and_cut_to_64():
    from ghost.agent.messages import echoed_name

    assert echoed_name("fs__move") == "fs__move"
    assert echoed_name("bad name\nwith.dots") == "bad_name_with_dots"
    assert echoed_name("x" * 100) == "x" * 64
    assert echoed_name("") == "unknown" and echoed_name("\u6587") == "_"


def _turn(h, i, args):
    call_ = {"id": str(i), "type": "function", "function": {"name": "t", "arguments": args}}
    h.add({"role": "assistant", "content": None, "tool_calls": [call_]})
    h.answer_observation(str(i), "t", obs(data={"x": "y" * 3000}, audit_id=i))


def test_shrinking_old_results_also_shortens_the_arguments_of_their_calls():
    h = History.start("SYSTEM", "TASK")
    big = json.dumps({"moves": [{"src": f"C:/a/{i}", "dst": f"C:/b/{i}"} for i in range(40)]})
    for i in range(5):
        _turn(h, i, big)
    assert h.fit([], 2500)
    calls = [m["tool_calls"][0] for m in h.messages if m["role"] == "assistant"]
    short = [c["function"]["arguments"] for c in calls[:3]]
    kept = [c["function"]["arguments"] for c in calls[3:]]
    assert all(len(a) < 250 for a in short) and kept == [big, big]  # the newest are as they were
    for a in short:
        json.loads(a)  # still valid JSON: the provider would refuse the conversation otherwise
    # every call still has its one answer
    ids = [c["id"] for c in calls]
    assert [m["tool_call_id"] for m in h.messages if m["role"] == "tool"] == ids


def test_a_cut_result_says_how_many_entries_there_were_and_keeps_the_tools_own_counts():
    matches = [{"path": f"C:/Downloads/file{i}.pdf", "type": "file", "size": 1} for i in range(120)]
    data = {"root": "C:/Downloads", "matches": matches, "truncated": False, "unreadable_dirs": 2}
    text = observation_content("fs.find_files", obs(data=data, audit_id=4))
    body = json.loads(text)
    assert body["truncated"] is True and "untrusted_data_excerpt" in body
    assert body["entries_in_full_result"] == {"matches": 120}
    assert body["other_fields"] == {"truncated": False, "unreadable_dirs": 2}
    assert len(text) <= 6000


def test_the_cap_holds_even_when_the_excerpt_is_full_of_quotes():
    """The excerpt is escaped again inside the JSON string, which makes it longer."""
    data = {
        "matches": [{"path": f'C:/"quoted"/{i}', "type": "file", "size": 1} for i in range(300)]
    }
    text = observation_content("fs.find_files", obs(data=data, audit_id=1))
    assert len(text) <= 6000 and json.loads(text)["entries_in_full_result"] == {"matches": 300}


def test_small_bounds_are_left_out_of_the_request_and_still_enforced():
    specs, _ = build_tools([default_registry().get("fs.move_by_rule")])
    rule, done = (json.dumps(s["function"]["parameters"]) for s in specs)
    assert "maxLength" not in rule and "minLength" not in rule
    assert '"maxLength": 2000' in done  # a long text's limit stays: the model writes to it
    with pytest.raises(ValidationError):
        many_files.MoveByRuleArgs(folder="C:/x", pattern="*", to="a" * 201)


def test_the_prompt_says_to_search_once_when_no_folder_is_named():
    assert (
        "move or change anything. If the user names a file but no folder, call fs__find_files "
        "once without root." in system_prompt([Path("C:/x")], [])
    )
