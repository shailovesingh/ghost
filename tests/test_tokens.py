"""What a task cost (Phase 8a): the report ends with one line of model use, and the audit row that
closes the task carries the same numbers. Summed from the `usage` the provider already returns;
a picture sent to the vision model is counted apart."""

import io
import json

import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, finish
from test_agent_resume import go as go_saved
from test_agent_resume import renv, resume, second_process  # noqa: F401 (fixture and helpers)

from ghost.agent.graph import run_task
from ghost.agent.messages import agent_tool_names
from ghost.agent.record import TASK_END, format_report
from ghost.llm import Reply, Usage


def said(prompt: int, completion: int, *calls) -> Reply:
    return Reply(
        tool_calls=list(calls),
        usage=Usage(
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
        ),
        finish_reason="tool_calls",
    )


@pytest.fixture
def tenv(tmp_path):
    env = make_env(tmp_path, desktop_apps=())
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    return env


def go(env, llm, **kw):
    return run_task("t", llm, env.executor, env.registry, out=io.StringIO(), **kw)


def end_rows(env):
    return [r for r in env.all_rows() if r["tool"] == TASK_END]


def test_the_report_ends_with_the_sum_of_what_the_provider_said(tenv):
    llm = FakeLLM(
        said(1000, 40, call("sys__info", {})),
        said(1300, 25, finish("done", "ok")),
    )
    r = go(tenv, llm)
    assert (r.prompt_tokens, r.completion_tokens, r.tokens, r.model_calls) == (2300, 65, 2365, 2)
    last = format_report(r).splitlines()[-1]
    assert last.startswith("Model: 2 calls, 2300 tokens in, 65 out ") and last.endswith("s)")
    assert "vision" not in last and "estimated" not in last


def test_one_call_is_not_called_calls(tenv):
    r = go(tenv, FakeLLM(said(10, 2, finish("done", "x"))))
    assert "Model: 1 call, 10 tokens in, 2 out" in format_report(r)


def test_the_audit_row_that_closes_the_task_carries_the_same_numbers(tenv):
    r = go(tenv, FakeLLM(said(500, 20, call("sys__info", {})), said(600, 10, finish("done", "ok"))))
    (row,) = end_rows(tenv)
    assert row["caller"] == "agent" and row["status"] == "done" and row["risk"] is None
    assert json.loads(row["args_json"]) == {
        "model_calls": 2,
        "tokens_in": 1100,
        "tokens_out": 30,
        "estimated_tokens": 0,
        "vision_calls": 0,
        "vision_tokens": 0,
    }
    assert row["task_id"] and row["call_id"] is None and row["id"] > r.actions[-1].audit_id
    assert row["reason"].startswith("done")


def test_the_closing_row_is_not_a_tool_call_so_nothing_reads_it_as_one(tenv):
    go(tenv, FakeLLM(said(1, 1, finish("done", "ok"))))
    (row,) = end_rows(tenv)
    assert tenv.audit.find_call(row["task_id"], "1") is None
    assert tenv.audit.last_call_number(row["task_id"]) == 0
    assert tenv.audit.read_private(row["task_id"]) is False


def test_a_task_that_ends_badly_still_has_its_row_and_its_numbers(tenv):
    r = go(tenv, FakeLLM(said(7, 1, call("fs__made_up", {})), said(7, 1, call("fs__also", {}))))
    r2 = go(tenv, FakeLLM(said(9, 1, finish("failed", "no"))))
    rows = end_rows(tenv)
    assert [json.loads(x["args_json"])["tokens_in"] for x in rows] == [r.prompt_tokens, 9]
    assert rows[1]["status"] == r2.status == "failed"


def test_a_row_that_cannot_be_written_does_not_lose_the_report(tenv, monkeypatch):
    real = tenv.audit.record

    def record(**fields):
        if fields.get("tool") == TASK_END:
            raise OSError("disk full")
        return real(**fields)

    monkeypatch.setattr(tenv.audit, "record", record)
    r = go(tenv, FakeLLM(said(5, 5, finish("done", "ok"))))
    assert r.status == "done" and "Model: 1 call" in format_report(r)
    assert end_rows(tenv) == []


def test_a_refused_request_is_an_estimate_and_never_in_the_exact_numbers(tenv):
    from fake_llm import api_error

    r = go(tenv, FakeLLM(api_error("tool_rejected", "bad call"), said(8, 2, finish("done", "x"))))
    assert (r.prompt_tokens, r.completion_tokens) == (8, 2) and r.estimated_tokens > 0
    assert "+ about" in format_report(r).splitlines()[-1]
    assert json.loads(end_rows(tenv)[0]["args_json"])["estimated_tokens"] == r.estimated_tokens


def test_pictures_are_counted_apart_from_the_chat(tmp_path):
    from test_vision_tools import V

    v = V(tmp_path)  # a vision model whose answers cost 905 tokens each
    llm = FakeLLM(
        said(100, 10, call("desktop__describe", {"window": "w:1", "question": "what?"})),
        said(120, 10, finish("done", "it is a window", [1])),
    )
    r = run_task("t", llm, v.env.executor, v.env.registry, out=io.StringIO())
    assert r.actions[0].status == "ok"
    assert (r.prompt_tokens, r.completion_tokens, r.tokens) == (220, 20, 240)  # chat only
    assert (r.vision_calls, r.vision_tokens) == (1, 905)
    assert "; vision: 1 call, 905 tokens" in format_report(r).splitlines()[-1]
    row = [x for x in v.env.all_rows() if x["tool"] == TASK_END][0]
    assert json.loads(row["args_json"])["vision_tokens"] == 905


def test_a_picture_that_was_refused_costs_nothing(tmp_path):
    from test_vision_tools import V

    v = V(tmp_path)
    v.env.approver.approve = False  # the owner says no: nothing is sent
    llm = FakeLLM(
        said(100, 10, call("desktop__describe", {"window": "w:1", "question": "what?"})),
        said(100, 10, finish("failed", "denied")),
    )
    r = run_task("t", llm, v.env.executor, v.env.registry, out=io.StringIO())
    assert (r.vision_calls, r.vision_tokens) == (0, 0) and v.vision.calls == []
    assert "vision" not in format_report(r).splitlines()[-1]


def test_a_second_task_on_the_same_executor_does_not_inherit_the_first_ones_pictures(tmp_path):
    from test_vision_tools import V

    v = V(tmp_path, answers=("one", "two"))

    def ask(n):
        llm = FakeLLM(
            said(1, 1, call("desktop__describe", {"window": "w:1", "question": f"q{n}"})),
            said(1, 1, finish("done", "x", [])),
        )
        return run_task("t", llm, v.env.executor, v.env.registry, out=io.StringIO())

    first, second = ask(1), ask(2)
    assert (first.vision_calls, second.vision_calls) == (1, 1)


def test_the_totals_continue_after_a_resume_and_each_stretch_has_a_row(renv):  # noqa: F811
    from conftest import FakeApprover  # noqa: F401

    llm = FakeLLM(
        said(100, 5, call("sys__info", {})),
        said(200, 5, call("sys__info", {"x": 1})),
        on_chat=lambda n: renv.cancel.cancel() if n == 2 else None,
    )
    r = go_saved(renv, llm)
    assert r.resumable and (r.prompt_tokens, r.completion_tokens) == (300, 10)
    r2 = resume(renv, second_process(renv), FakeLLM(said(50, 5, finish("done", "ok"))), r.task_id)
    assert (r2.prompt_tokens, r2.completion_tokens, r2.model_calls) == (350, 15, 3)
    rows = end_rows(renv)
    assert [json.loads(x["args_json"])["tokens_in"] for x in rows] == [300, 350]
    assert [x["status"] for x in rows] == ["cancelled", "done"]
