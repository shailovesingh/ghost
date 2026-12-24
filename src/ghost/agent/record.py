"""What a task is and how it is reported: limits, Ghost's own record, the evidence rule for
`finish`, and the text the owner reads at the end. Pure data and rules, no I/O, no LangGraph.

The graph (`graph.py`) does the work and uses these. Nothing here grants anything.
"""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ghost.agent.messages import FinishArgs
from ghost.security.approval import printable
from ghost.tools.base import WEB_SEARCH

_SHOWN_ARGS = 160  # characters of a call's arguments shown on the terminal and in the record
_SHOWN_SEARCH = 500  # a whole query of 200 characters, quoted
_SHOWN_PATH = 2000  # a written file's path is kept whole up to this (A192)
# Tools whose arguments hold the text of a file, which may come from a private one (A168)
TEXT_TOOLS = ("fs.write_text", "fs.overwrite_text")
# only a path that comes first counts: anchored, so nothing inside the text can pass for it
FIRST_PATH = re.compile(r'\{\s*"path"\s*:\s*("(?:[^"\\]|\\.)*")')
_SHOWN_TOOL_NAME = 100


@dataclass(frozen=True)
class Limits:
    """Fixed limits (decision D24). Reaching one ends the task as `unfinished`."""

    model_calls: int = 15  # the free plan allows 100 requests a day
    failed_in_a_row: int = 3  # it is stuck
    same_call: int = 3  # the Nth identical call is not run: it is looping
    user_denials: int = 3  # in total (A25): after that the owner is not asked again
    seconds: float = 600.0  # not counting time spent waiting for approval
    tokens: int = 60_000  # the free plan allows 200K a day
    input_tokens: int = 5_000  # estimated size of one request: the plan allows 8K a minute


LIMITS = Limits()

# The audit row that closes a task (or a stretch of it, before a stop): not a tool call, so it has
# no risk, decision or call number. Its arguments hold the model's use (Phase 8a).
TASK_END = "task.end"

# What the approver says when nobody answered the question (not a "no"): see security/approval.py.
UNANSWERED = (
    "timed out",
    "no input",
    "not a terminal",
    "could not discard",
    "cancelled",
    "interrupted",
    "no answer",
)


def audit_kind(row: dict[str, Any] | None) -> str:
    """What the audit log says about a call: `again` (it never began, or it only reads: prepare
    and ask afresh), `denied` (the owner said no) or `ran` (it began: never repeated, D34). The
    The loop uses it to catch up with the log; the host, to refuse a call number already used."""
    if row is not None and row["tool"] == WEB_SEARCH and row["decision"] == "allow":
        return "ran"  # its words left this computer: never sent again by itself
    if row is None or (row["decision"] == "allow" and (row["risk"] or 0) <= 1):
        return "again"
    if row["approved"] == 1 or row["status"] == "started":
        return "ran"
    error = row["error"] or ""
    answered_no = error.startswith("not approved: ") and not any(m in error for m in UNANSWERED)
    return (
        "denied" if row["approved"] == 0 and row["status"] == "denied" and answered_no else "again"
    )


Status = Literal["done", "failed", "needs_user", "unfinished", "stopped", "cancelled"]
_EXIT_CODES: dict[str, int] = {
    "done": 0,
    "failed": 1,
    "needs_user": 1,
    "unfinished": 1,
    "stopped": 3,
    "cancelled": 130,
}


class ActionRecord(BaseModel):
    """One call, as Ghost saw it (from its own observation, not from what the model says)."""

    n: int
    tool: str
    args: str  # escaped and shortened
    status: str  # ok, error, denied, invalid, cancelled, skipped
    denied_by: str | None = None
    verified: bool | None = None
    audit_id: int | None = None
    error: str | None = None
    operations: int | None = None  # how many operations the owner was asked to approve


class TaskResult(BaseModel):
    status: Status
    summary: str = ""  # the model's own words: untrusted, escaped when printed
    reason: str = ""  # why Ghost stopped (written by Ghost)
    answer_only: bool = False  # `done` with no evidence: an answer, not a verified result
    evidence: list[int] = Field(default_factory=list)
    actions: list[ActionRecord] = Field(default_factory=list)
    model_calls: int = 0
    tokens: int = 0  # as the provider reported it
    prompt_tokens: int = 0  # the part of `tokens` that was sent to the model (Phase 8a)
    completion_tokens: int = 0  # the part that the model wrote
    estimated_tokens: int = 0  # requests the provider refused (no count came back): our estimate
    vision_calls: int = 0  # pictures sent to the vision model, counted apart from the chat
    vision_tokens: int = 0
    seconds: float = 0.0
    # Phase 4: the task was cut short in a way the owner can continue with `ghost resume`
    # (Ctrl+C, the Stop key, an unanswered prompt, a provider problem; never a limit)
    resumable: bool = False
    task_id: str | None = None
    # The D29 mark at the end of the task, set by the host (never by the box): a reply to this
    # task starts with it (D68)
    private: bool = False
    # Things the owner should know that are not part of how the task went, written by Ghost (for
    # example: the history entry could not be saved). Printed in the report.
    notes: list[str] = Field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.status]


def shown(text: str, limit: int = _SHOWN_ARGS) -> str:
    text = printable(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def shown_args(tool: str, raw: str) -> str:
    """A call's arguments for the screen and the report: cut, except the words of a search, which
    are shown whole and readable however the model wrote them (D65, A189), and the path of a
    written file, which a reply and the history must be able to name (A192)."""
    if tool in TEXT_TOOLS:
        with contextlib.suppress(ValueError, RecursionError):  # not JSON: long text was cut
            args = json.loads(raw)
            if isinstance(args, dict) and "path" in args:  # first, if the model put it later
                raw = json.dumps({"path": args.pop("path"), **args}, ensure_ascii=False)
        text = printable(raw)
        path = FIRST_PATH.match(text)
        keep = min(path.end(), _SHOWN_PATH) + 40 if path else 0
        return shown(raw, max(_SHOWN_ARGS, keep))
    if tool.startswith("mcp."):
        with contextlib.suppress(ValueError, RecursionError):
            args = json.loads(raw)
            if isinstance(args, dict) and {"service", "tool"} <= args.keys():
                # first, however the model ordered them: the history keeps only these two
                head = {"service": args.pop("service"), "tool": args.pop("tool")}
                raw = json.dumps(head | args, ensure_ascii=False)
                return shown(raw, max(_SHOWN_ARGS, len(json.dumps(head)) + 40))
    if tool == WEB_SEARCH:
        with contextlib.suppress(ValueError, RecursionError):
            args = json.loads(raw)
            if isinstance(args, dict) and args.keys() == {"query"}:
                return shown(json.dumps(args, ensure_ascii=False), _SHOWN_SEARCH)
    return shown(raw)


def stop(status: Status, reason: str, *, resumable: bool = False) -> TaskResult:
    return TaskResult(status=status, reason=reason, resumable=resumable)


def skipped(n: int, tool: str, args: str, why: str) -> ActionRecord:
    return ActionRecord(
        n=n, tool=tool[:_SHOWN_TOOL_NAME], args=shown(args), status="skipped", error=why
    )


def judge_finish(raw: str, by_audit: dict[int, ActionRecord]) -> TaskResult | str:
    """Accept `finish` (a `TaskResult` carrying the model's claim) or return the reason it is
    rejected, which goes back to the model. `done` must cite successful calls of this task."""
    try:
        args = FinishArgs.model_validate_json(raw.strip() or "{}")
    except ValidationError as e:
        parts = [
            f"{'.'.join(map(str, err['loc'])) or '<args>'}: {err['msg']}" for err in e.errors()
        ]
        return "finish rejected, invalid arguments: " + "; ".join(parts)
    if args.outcome != "done":
        return TaskResult(status=args.outcome, summary=args.summary, evidence=args.evidence)
    if not args.evidence:
        return TaskResult(status="done", summary=args.summary, answer_only=True)
    problems = []
    for audit_id in dict.fromkeys(args.evidence):
        record = by_audit.get(audit_id)
        if record is None:
            problems.append(f"{audit_id} is not a call made in this task")
        elif record.status != "ok":
            problems.append(f"{audit_id} did not succeed (it was {record.status})")
        elif record.verified is False:
            problems.append(f"{audit_id} failed its own verification")
    if problems:
        return (
            "finish rejected: evidence must be audit_id numbers of successful calls from this "
            "task. " + "; ".join(problems) + ". Fix the evidence, or finish with outcome "
            "'failed' or 'needs_user'."
        )
    return TaskResult(status="done", summary=args.summary, evidence=args.evidence)


# --- Ghost's own account of the task -------------------------------------------------------


def describe(a: ActionRecord) -> str:
    if a.status == "ok":
        checked = {True: "verified", False: "verification failed", None: "effect not checked"}
        return f"ok ({checked[a.verified]}), audit #{a.audit_id}"
    who = {"user": " by you", "timeout": " (no answer to the prompt)", "policy": " by policy"}
    text = a.status + (who.get(a.denied_by or "", "") if a.status == "denied" else "")
    return (
        text
        + (f": {a.error}" if a.error else "")
        + (f", audit #{a.audit_id}" if a.audit_id else "")
    )


def format_actions(actions: list[ActionRecord]) -> list[str]:
    """Ghost's own record, line by line (also shown when a saved task is resumed)."""
    if not actions:
        return ["  no tool was run"]
    lines = []
    for a in actions:
        count = f"  ({a.operations} operations)" if a.operations and a.operations > 1 else ""
        lines.append(f"  [{a.n}] {printable(a.tool)} {a.args}{count}")
        lines.append(
            f"      {describe(a) if a.status != 'skipped' else 'not run: ' + (a.error or '')}"
        )
    return lines


def _paragraph(text: str) -> str:
    """The model's words, with everything a terminal would interpret escaped (finding A2)."""
    return "\n".join(printable(line) for line in text.splitlines())


def format_report(r: TaskResult) -> str:
    """What the owner reads at the end. The record is built from Ghost's observations; the
    model's summary is shown beside it and is clearly labelled as the model's claim."""
    ran = any(a.status != "skipped" for a in r.actions)  # even a failed batch may have changed
    if not r.answer_only:  # something, so "nothing was changed" is only said if no tool ran
        done_note = ""
    elif ran:
        done_note = " (the model cited no evidence: see Ghost's record below)"
    else:
        done_note = " (an answer only: nothing was changed or checked on your computer)"
    heads = {
        "done": "DONE" + done_note,
        "failed": "FAILED (the model says it could not do it)",
        "needs_user": "NEEDS YOU (the model says you have to act)",
        "unfinished": "UNFINISHED",
        "stopped": "STOPPED",
        "cancelled": "CANCELLED",
    }
    lines = ["", f"Result: {heads[r.status]}"]
    if r.reason:
        lines.append(f"Why it ended: {printable(r.reason)}")
    if r.summary:
        lines += ["", "The model's summary (its own claim, not checked by Ghost):"]
        # Every line starts with a marker Ghost's own record never uses, so the model cannot
        # draw a record of its own that looks like the real one (A26).
        lines += ["  | " + line for line in _paragraph(r.summary).splitlines()]
    lines += ["", "Ghost's record of what happened:", *format_actions(r.actions)]
    bad = [a for a in r.actions if a.status not in ("ok", "skipped") or a.verified is False]
    if r.status == "done" and bad:
        lines += [
            "",
            f"Note: {len(bad)} action(s) above failed or were denied; the summary may not say so.",
        ]
    lines += [f"Note: {printable(n)}" for n in r.notes]
    if r.resumable and r.task_id:
        lines.append(f"This task can be continued: ghost resume {r.task_id}")
    if r.status == "done" and r.evidence:
        lines.append(
            f"The model cited audit ids {r.evidence}; Ghost checked that each succeeded "
            "and did not fail its own check."
        )
    guessed = (
        f" + about {r.estimated_tokens} estimated for refused requests"
        if r.estimated_tokens
        else ""
    )
    pictures = (
        f"; vision: {r.vision_calls} call{'s' * (r.vision_calls != 1)}, {r.vision_tokens} tokens"
        if r.vision_calls
        else ""
    )
    lines.append(
        f"Model: {r.model_calls} call{'s' * (r.model_calls != 1)}, {r.prompt_tokens} tokens in, "
        f"{r.completion_tokens} out"
        f"{guessed}{pictures} ({r.seconds}s)"
    )
    return "\n".join(lines)
