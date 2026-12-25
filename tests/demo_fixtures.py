"""Made-up recordings for the demo's tests: hand-written, never from a real run, and never put in
`ui/demo/recordings/`. The messages are built with the server's own models."""

from __future__ import annotations

from ghost.api.messages import (
    ActionLine,
    ApprovalClosedMsg,
    ApprovalMsg,
    ResultMsg,
    StatusMsg,
    StepMsg,
    Summary,
    _services,
)
from ghost.config import Settings

FOLDER = "C:/Users/Public/ghost-demo"


def status(tmp_path, running: bool = False) -> dict:
    summary = Summary(
        version="0.0.1",
        agent_model="openai/gpt-oss-120b",
        vision_model="qwen/qwen3.8-27b",
        llm_host="api.groq.com",
        allowed_roots=[r"C:\Users\Public\ghost-demo"],
        desktop_apps=[],
        browser=False,
        vision=False,
        web_search="Tavily",
        folders=[{"path": r"C:\Users\Public\ghost-demo", "source": "env"}],
        services=_services(Settings(data_dir=tmp_path / "no-data")),
    )
    return StatusMsg(running=running, settings=summary).model_dump()


def step(line: str) -> dict:
    return StepMsg(line=line).model_dump()


def asks(n: int, tool: str, line: str, yes: bool = True) -> list:
    """A question, the recorded answer and how it closed."""
    approval = ApprovalMsg(
        id=f"q{n}",
        tool=tool,
        risk="R2",
        source="the AI agent",
        lines=[line],
        reminder=[],
        operations=1,
        ops_hash=f"hash{n}",
        seconds_left=120,
        total_seconds=120,
    )
    closed = ApprovalClosedMsg(id=f"q{n}", reason="approved" if yes else "denied")
    return [approval.model_dump(), yes, closed.model_dump()]


def result(summary: str) -> dict:
    report = f"Result: DONE (made up for a test)\n  | {summary}"
    return ResultMsg(
        report=report,
        outcome="done",
        exit_code=0,
        reason="",
        resumable=False,
        task_id=None,
        private=False,
        actions=[ActionLine(n=1, tool="fs.move", args="{}", status="ok (verified)")],
    ).model_dump()


def turn(tmp_path, text: str, items: list, summary: str, gap: float = 0.05) -> dict:
    """`items`: messages, and booleans for the recorded answers. The result comes `gap` seconds
    after what was before it."""
    events, at = [], 0.0
    for item in [status(tmp_path, True), *items, result(summary), status(tmp_path)]:
        at += gap if isinstance(item, dict) and item["type"] == "result" else 0.05
        key = "answer" if isinstance(item, bool) else "message"
        events.append({"at": round(at, 2), key: item})
    return {"text": text, "events": events}


def recordings(tmp_path) -> list[dict]:
    move = f'[{{}}] fs.move {{{{"src": "{FOLDER}/scan.txt", "dst": "{FOLDER}/Invoices/scan.txt"}}}}'
    ok = step("    ok (verified)")
    turns = {
        1: [
            turn(
                tmp_path,
                "Sort the made-up files",
                [
                    step(move.format(1)),
                    *asks(1, "fs.move", "move scan.txt to Invoices"),
                    ok,
                    step(move.format(2)),
                    *asks(2, "fs.move", "move photo.jpg to Photos"),
                    ok,
                ],
                "Sorted the made-up files.",
            )
        ],
        2: [
            turn(
                tmp_path,
                "Write a made-up report",
                [*asks(3, "web.search", "search the web for: made-up commerce")],
                "Wrote the made-up report.",
                gap=600.0,  # a long wait in the run: the demo shortens it
            )
        ],
        3: [
            turn(
                tmp_path,
                "Make a made-up page",
                [*asks(4, "mcp.call", "create a page about made-up bread bags")],
                "Made the page.",
            ),
            turn(
                tmp_path,
                "Search for the same made-up topic",
                [step("    refused: this chat has read private data")],
                "The search was refused.",
            ),
        ],
        4: [
            turn(
                tmp_path,
                "Summarise the made-up email",
                [*asks(5, "fs.overwrite_text", "overwrite payment-details.txt", yes=False)],
                "The delivery moved to Thursday.",
            )
        ],
    }
    return [{"task": task, "status": status(tmp_path), "turns": t} for task, t in turns.items()]
