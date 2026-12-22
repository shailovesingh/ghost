"""The vision eval set: `uv run pytest -m vision` (opt-in, skipped by default; Windows only).

It shows a Ghost-owned window with ten controls (`helpers/vision_window.py`) to the REAL vision
model, through the real executor and the real masking, and checks what comes back. It uses the
owner's key and quota (about 15 requests of about 1,500-2,000 input tokens). Run by the owner or
the orchestrator, not by the developer or architect agents (decision D25).

The free tier allows about 7,000 input tokens a minute for the vision model, so a run takes
several minutes: the SDK waits out a 429 that comes with a `retry-after`, this file paces its
requests and, if a rate limit still ends a call, waits and asks again. Only the test window's
pixels are sent (everything outside it is black): no screen content of the owner's.

Thresholds (plan section 8): `find` at least 8 of 10 right, and a wrong pick must still be a real
element of the window; `describe` at least 4 of 5 answers that hold the expected words.
"""

from __future__ import annotations

import sys
import time

import pytest
from conftest import FakeApprover

from ghost.agent.messages import agent_tool_names
from ghost.config import Settings
from ghost.executor import Executor
from ghost.llm import LLM
from ghost.storage import AuditLog
from ghost.tools import default_registry

pytestmark = [
    pytest.mark.vision,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop only"),
]

PACE_S = 10.0  # between requests: about three a minute keeps under the free tier's token limit
RATE_LIMIT_WAIT_S = 25.0
RATE_LIMIT_TRIES = 8

# (what the agent is asked to find, the automation id of the control that is the right answer)
FIND_QUESTIONS = [
    ("the button labelled Save", "201"),
    ("the button labelled Cancel", "202"),
    ("the button labelled Search", "203"),
    ("the check box", "204"),
    ("the empty text input box", "205"),
    ("the red square", "206"),
    ("the green square", "207"),
    ("the blue square", "208"),
    ("the yellow square", "209"),
    ("the line of text that says Order 4417 ready", "210"),
]
# (the question, words of which at least one must be in the answer, case does not matter)
DESCRIBE_QUESTIONS = [
    (
        "What does the line of text in the middle of this window say? Give the exact words.",
        ["4417"],
    ),
    ("What is written on the first button at the left of the top row?", ["save"]),
    ("Is there a check box in this window, and what is its label?", ["remember"]),
    ("What colour is the right-most square in the bottom row?", ["yellow"]),
    ("What is the title of this window?", ["vision", "eval"]),
]
FIND_PASS, DESCRIBE_PASS = 8, 4


@pytest.fixture
def live(tmp_path):
    settings = Settings(
        allowed_roots=[],
        data_dir=tmp_path / "data",
        desktop_apps=["python"],  # the helper window runs as python.exe
        vision=True,
    )  # everything else (key, models, endpoint) comes from the real environment and .env
    if settings.groq_api_key is None:
        pytest.skip("no API key configured (GROQ_API_KEY)")
    registry = default_registry()
    llm = LLM(settings)
    executor = Executor(
        registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db"),
        FakeApprover(approve=True),  # the picture of the test window only: approved for the run
        agent_tools=agent_tool_names(registry, settings),
        vision=llm.describe,
    )
    return executor


def ask(executor: Executor, tool: str, args: dict):
    """Run the tool as the agent would; wait out a rate limit that outlasted the SDK's retries."""
    for _ in range(RATE_LIMIT_TRIES):
        obs = executor.execute(tool, args, caller="agent")
        if obs.status == "error" and "rate_limit" in (obs.error or ""):
            time.sleep(RATE_LIMIT_WAIT_S)
            continue
        time.sleep(PACE_S)
        return obs
    pytest.fail(f"still rate limited after {RATE_LIMIT_TRIES} tries: {obs.error}")


def test_the_vision_model_finds_controls_and_describes_the_eval_window(live, start_vision_window):
    title, hwnd, _ = start_vision_window()
    ref = f"w:{hwnd}"
    tree = live.execute("desktop.ui_tree", {"window": ref, "max_depth": 6}, caller="agent")
    assert tree.ok, tree.error
    real = {n["ref"]: n for n in tree.data["nodes"] if n.get("ref")}
    by_id = {n["automation_id"]: n["ref"] for n in real.values() if n.get("automation_id")}

    report, right = [], 0
    for description, wanted in FIND_QUESTIONS:
        obs = ask(live, "desktop.find", {"window": ref, "description": description})
        assert obs.ok, f"{description!r}: {obs.error}"
        got = obs.data.get("element", {}).get("ref") if obs.data["found"] else None
        # a wrong pick must still be a real element of the window (never invented)
        assert got is None or got in real, (
            f"{description!r}: {got!r} is not an element of the window"
        )
        ok = got == by_id[wanted]
        right += ok
        report.append(
            f"find {description!r}: {'ok' if ok else 'WRONG'} ({obs.data.get('reason', '')})"
        )

    good = 0
    for question, words in DESCRIBE_QUESTIONS:
        obs = ask(live, "desktop.describe", {"window": ref, "question": question})
        assert obs.ok, f"{question!r}: {obs.error}"
        answer = obs.data["answer"]
        ok = any(w in answer.lower() for w in words)
        good += ok
        report.append(f"describe {question!r}: {'ok' if ok else 'WRONG'}: {answer[:100]!r}")

    summary = "\n".join(report)
    print(summary)  # shown with -s, and kept in the failure message below
    assert right >= FIND_PASS, f"find: {right}/10 right (need {FIND_PASS})\n{summary}"
    assert good >= DESCRIBE_PASS, f"describe: {good}/5 good (need {DESCRIBE_PASS})\n{summary}"
