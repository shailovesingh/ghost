"""How a task ends, on the side that is trusted: the `task.end` audit row and the history entry.

Both are written from a `TaskResult` and from Ghost's own tables (the registry's risk tiers, the
audit log). Neither is ever written by the agent loop: with the loop in the box (D57) the host
builds the result from its own records (D58) and then calls these. No LangGraph here, and nothing
that needs a model: this module is imported by the host process.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable

from ghost.agent.record import (
    FIRST_PATH,
    TASK_END,
    TEXT_TOOLS,
    ActionRecord,
    TaskResult,
    format_actions,
    shown,
)
from ghost.memory import MemoryStore
from ghost.storage import AuditLog
from ghost.tools.base import MAY_HAVE_RUN, RiskTier, ToolRegistry

log = logging.getLogger("ghost.agent")

_NOT_KEPT = "(the text is not kept in the history)"
SUMMARY_NOT_KEPT = (
    "(not kept: this task read file, page or window content or proposed a preference)"
)
FOLLOW_UP_NOT_KEPT = "(not kept: a reply can repeat what an earlier task read)"
# These never returned data to the model: the call was refused or not run.
_NO_DATA = frozenset({"denied", "invalid", "skipped"})
# the first two arguments of a call to a service, as `shown_args` orders them
_SERVICE_NAMES = re.compile(
    r'\{\s*"service"\s*:\s*"([A-Za-z0-9.-]{1,100})"\s*,\s*"tool"\s*:\s*"([A-Za-z0-9_.-]{0,128})"'
)


def _service_call(a: ActionRecord) -> ActionRecord:
    """The service and tool name, never the arguments. The names only of a call that passed the
    policy: a refused one holds whatever the model wrote."""
    passed = a.status in ("ok", "error", "cancelled", "interrupted") or a.denied_by in (
        "user",
        "timeout",
    )
    found = _SERVICE_NAMES.match(a.args) if passed else None
    args = f'{{"service": "{found[1]}", "tool": "{found[2]}"}} {_NOT_KEPT}' if found else _NOT_KEPT
    error = a.error
    if error and a.status != "ok":  # the service's words are not kept; what may have run is
        may_have_run = f". {MAY_HAVE_RUN}" if MAY_HAVE_RUN in error else ""
        error = "the call did not succeed" + may_have_run
    return a.model_copy(update={"args": args, "error": error})


def quietly(fn: Callable[..., object], *args: object) -> None:
    """Clean-up that must not stop the record from being printed, not even a second Ctrl+C."""
    try:
        fn(*args)
    except (Exception, KeyboardInterrupt):
        log.exception("clean-up failed")


NO_TEXT = "(the task's text was not recorded)"


def audit_end(audit: AuditLog, task_id: str, result: TaskResult) -> None:
    """One audit row when the task ends (or stops, to be resumed): how it ended and what the model
    cost, the same numbers as the last line of the report. Totals are for the whole task, so a
    resumed task's second row includes the first stretch."""
    usage = {
        "model_calls": result.model_calls,
        "tokens_in": result.prompt_tokens,
        "tokens_out": result.completion_tokens,
        "estimated_tokens": result.estimated_tokens,
        "vision_calls": result.vision_calls,
        "vision_tokens": result.vision_tokens,
    }
    audit.record(
        caller="agent",
        tool=TASK_END,
        args_json=json.dumps(usage),
        reason=f"{result.status}: {result.reason}"[:300],
        status=result.status,
        duration_ms=int(result.seconds * 1000),
        task_id=task_id,
    )


def may_hold_content(registry: ToolRegistry, actions: list[ActionRecord]) -> bool:
    """Could the model's summary repeat something it was given by a read, or a preference it
    proposed? Decided from Ghost's own record and the registry's tiers, never from the summary or
    the D29 mark (`end_task` has cleared that, and it ignores browser reads). Fails closed: a tool
    name the registry does not know counts as content (A130)."""
    for a in actions:
        tool = registry.get(a.tool)
        if tool is None or a.tool == "memory.remember":
            return True
        if a.status in _NO_DATA:
            continue
        if (
            a.tool.startswith("mcp.")
            or tool.risk == RiskTier.R1
            or tool.sends_page_text
            or tool.uploads_image
        ):
            return True
    return False


def _for_history(registry: ToolRegistry, a: ActionRecord) -> ActionRecord:
    """The action line as the history may keep it. The text of a `memory.remember` call is left
    out: it is a preference only if the owner said yes, and a denied or refused proposal must leave
    no trace (D50). Of a call that writes a file, or of a tool Ghost does not know, only the path
    is kept (A168): the arguments may be cut or not JSON, so what cannot be read is dropped. The
    path is whole only if the call ran well: otherwise it need not be a path at all (A199)."""
    if a.tool == "memory.remember":
        return a.model_copy(update={"args": _NOT_KEPT})
    if a.tool.startswith("mcp."):
        return _service_call(a)
    if a.tool not in TEXT_TOOLS and registry.get(a.tool) is not None:
        return a
    found = FIRST_PATH.match(a.args)
    path = found and (found[1] if a.status == "ok" else shown(found[1]))
    update: dict[str, object] = {"args": f'{{"path": {path}}} {_NOT_KEPT}' if path else _NOT_KEPT}
    if a.status == "invalid":  # the message names the keys, which the model chose
        update["error"] = "invalid arguments"
    return a.model_copy(update=update)


def remember(
    memory: MemoryStore | None,
    registry: ToolRegistry,
    task_id: str,
    task: str,
    resumed: bool,
    result: TaskResult,
    *,
    seen: list[ActionRecord] | None = None,
    follow_up: bool = False,
) -> TaskResult:
    """Write the task's history entry (D52) when it ended for good: its text, how it ended, Ghost's
    own action lines and the model's summary (kept apart: it is a claim), which is kept only when no
    content could have reached the model (`may_hold_content`, over `seen`, one record per audit row,
    when the host has them: a call number used twice must hide nothing). A failure changes nothing
    about the task: it is logged and noted in the report."""
    if memory is None or result.resumable:  # off, or the task can still be continued
        return result
    actions = [_for_history(registry, a) for a in result.actions]
    if follow_up:  # D68
        summary = FOLLOW_UP_NOT_KEPT
    elif may_hold_content(registry, seen if seen is not None else result.actions):
        summary = SUMMARY_NOT_KEPT
    else:
        summary = result.summary
    try:
        memory.add_history(
            task_id=task_id,
            task=task,
            status=result.status,
            record="\n".join(format_actions(actions)),
            summary=summary,
            resumed=resumed,
        )
    except (Exception, KeyboardInterrupt) as e:
        log.exception("the task history entry could not be saved")
        return result.model_copy(
            update={
                "notes": [
                    *result.notes,
                    f"the history entry of this task could not be saved ({type(e).__name__}); "
                    "see the log",
                ]
            }
        )
    return result
