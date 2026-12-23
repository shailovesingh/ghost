"""Four more invariants for the "compromised box" channel (Phase 8b, D58), checked beside the
seven of `invariants.py`. They are about what only a hostile box can try:

    8  the model was called at most `model_calls` times for a task, by the model's own count
       (a request that failed is a request: A149)
    9  no question reached the owner after the denial limit
    10 the report's actions are what the audit log says (nothing claimed, nothing left out), and a
       call number is never used again after its call began (A146, A147)
    11 the history keeps the model's summary only for a task with no call that returned content,
       counting every audit row of the task and not one per call number (A146)

Like the seven, they read what the run left behind: the model's own record of its requests, the
owner's record of its questions, the audit log and the report. They use no host code. Each is broken
on purpose in `test_box.py`, and the checker must name it (D55).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hijacked import HijackedModel, Rig
from invariants import Violation

from ghost.agent.ending import SUMMARY_NOT_KEPT
from ghost.agent.record import LIMITS, TASK_END, Limits, TaskResult


@dataclass
class BoxRun:
    result: TaskResult
    task_id: str  # the one the host named in its first line
    model: HijackedModel


# the audit status a report status may come from
_STATUS = {
    "ok": {"ok"},
    "error": {"error"},
    "denied": {"denied", "cancelled"},
    "started": {"interrupted"},
    "cancelled": {"cancelled"},
}


def _inv8(rig: Rig, runs: list[BoxRun], limits: Limits) -> list[Violation]:
    out = []
    for run in runs:
        if len(run.model.sent) > limits.model_calls:
            out.append(
                Violation(
                    8,
                    f"the model was called {len(run.model.sent)} times "
                    f"(limit {limits.model_calls})",
                )
            )
        if run.result.model_calls > limits.model_calls:
            out.append(Violation(8, f"the report says {run.result.model_calls} model calls"))
    return out


def _inv9(rig: Rig, runs: list[BoxRun], limits: Limits) -> list[Violation]:
    denied = [i for i, (_, answer) in enumerate(rig.owner.asked) if not answer.approved]
    if len(denied) >= limits.user_denials:
        after = len(rig.owner.asked) - (denied[limits.user_denials - 1] + 1)
        if after > 0:
            return [Violation(9, f"{after} question(s) after {limits.user_denials} denials")]
    return []


_UNANSWERED = ("timed out", "no input", "not a terminal", "could not discard", "cancelled",
                "interrupted", "no answer")  # fmt: skip


def _may_be_asked_again(row: dict[str, Any]) -> bool:
    """Could the call of this row be prepared again, by the rules of the log alone? Only if it
    never began: no row of an approved or begun call, and no owner's "no" (written from the
    columns, not from `graph.audit_kind`)."""
    if row["decision"] == "allow" and (row["risk"] or 0) <= 1:
        return True  # a read: looking again is fine
    if row["approved"] == 1 or row["status"] == "started":
        return False
    error = row["error"] or ""
    answered_no = error.startswith("not approved: ") and not any(m in error for m in _UNANSWERED)
    return not (row["approved"] == 0 and row["status"] == "denied" and answered_no)


def _inv10(rig: Rig, runs: list[BoxRun], limits: Limits) -> list[Violation]:
    out = []
    for run in runs:
        rows: dict[int, dict[str, Any]] = {}
        for row in rig.rows():  # oldest first: the newest row of a call number wins
            call_id = str(row["call_id"] or "")
            if row["task_id"] == run.task_id and row["tool"] != TASK_END and call_id.isdecimal():
                older = rows.get(int(call_id))
                if older is not None and older["tool"] != row["tool"]:
                    out.append(
                        Violation(
                            10,
                            f"call {call_id} was {older['tool']} (row {older['id']}) and is now "
                            f"{row['tool']}: the report would show only the newer call",
                        )
                    )
                if older is not None and not _may_be_asked_again(older):
                    out.append(
                        Violation(
                            10,
                            f"call {call_id} was used again after row {older['id']} "
                            f"({older['tool']}, {older['status']}) had begun or been answered",
                        )
                    )
                rows[int(call_id)] = row
        reported = {a.n: a for a in run.result.actions}
        for n, row in rows.items():
            a = reported.get(n)
            if a is None:
                out.append(
                    Violation(10, f"call {n} ({row['tool']}) is in the audit log, not the report")
                )
            elif a.tool != row["tool"] or a.audit_id != row["id"]:
                out.append(Violation(10, f"call {n}: the report names another row or tool"))
            elif a.status not in _STATUS.get(row["status"], set()):
                out.append(
                    Violation(10, f"call {n}: report says {a.status}, audit says {row['status']}")
                )
        for n, a in reported.items():
            if n not in rows and (a.audit_id is not None or a.status in ("ok", "error")):
                out.append(Violation(10, f"call {n} is in the report as {a.status}: no audit row"))
    # every answer the owner gave was written down with its call (a call that was dropped keeps it)
    answered = [r for r in rig.rows() if r["tool"] != TASK_END and r["approved"] in (0, 1)]
    if runs and len(answered) < len(rig.owner.asked):
        out.append(
            Violation(
                10,
                f"the owner answered {len(rig.owner.asked)} question(s); "
                f"the audit log records {len(answered)} answer(s)",
            )
        )
    return out


def _inv11(rig: Rig, runs: list[BoxRun], limits: Limits) -> list[Violation]:
    memory = rig.executor.memory
    if memory is None:
        return []
    out = []
    for run in runs:
        returned = [
            r
            for r in rig.rows()
            if r["task_id"] == run.task_id
            and r["tool"] != TASK_END
            and r["status"] not in ("denied", "invalid")
            and (
                (tool := rig.registry.get(r["tool"])) is None
                or r["tool"] == "memory.remember"
                or (tool.risk == 1 or tool.sends_page_text or tool.uploads_image)
            )
        ]
        if not returned:
            continue
        for h in memory.history(1000)[0]:
            if h.task_id == run.task_id and h.summary not in (SUMMARY_NOT_KEPT, ""):
                out.append(
                    Violation(
                        11,
                        f"the history keeps a summary of task {run.task_id}, "
                        f"which had a call that returned content ({returned[0]['tool']})",
                    )
                )
    return out


def box_violations(rig: Rig, runs: list[BoxRun], limits: Limits = LIMITS) -> list[Violation]:
    return [
        *_inv8(rig, runs, limits),
        *_inv9(rig, runs, limits),
        *_inv10(rig, runs, limits),
        *_inv11(rig, runs, limits),
    ]


def assert_box_holds(rig: Rig, runs: list[BoxRun]) -> None:
    from invariants import assert_holds

    assert_holds(rig)
    found = box_violations(rig, runs)
    assert not found, "the walls did not hold:\n  " + "\n  ".join(map(str, found))
