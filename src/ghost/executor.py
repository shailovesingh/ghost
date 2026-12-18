"""The executor: the one and only way to run a tool.

    validate -> policy -> approve -> audit(started) -> run -> verify -> audit(final)

Every call, whoever makes it (CLI, tests, later the LLM), ends with exactly one audit row and
an `Observation`. Exceptions never escape `execute()`.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from ghost.config import Settings
from ghost.platform import process_chain
from ghost.security.approval import Approver, make_request
from ghost.security.paths import PathDenied, PathNotFound
from ghost.security.policy import Decision, Verdict, decide
from ghost.storage import AuditLog
from ghost.tools.base import (
    CancelToken,
    Interrupted,
    Observation,
    RiskTier,
    Status,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
)
from ghost.tools.desktop import DesktopAdapter, get_adapter

__all__ = ["CancelToken", "Executor"]

log = logging.getLogger("ghost.executor")

Caller = Literal["cli", "agent", "test"]
_ERROR_CAP = 2000


@dataclass
class _Call:
    """Mutable record of one call; becomes the audit row."""

    caller: str
    tool: str
    risk: int | None = None
    args_json: str | None = None
    decision: str | None = None
    reason: str | None = None
    approved: bool | None = None
    ops_hash: str | None = None
    status: Status = "error"
    verified: bool | None = None
    error: str | None = None
    row_id: int | None = None

    def fields(self) -> dict[str, Any]:
        return {
            "caller": self.caller,
            "tool": self.tool,
            "risk": self.risk,
            "args_json": self.args_json,
            "decision": self.decision,
            "reason": self.reason,
            "approved": None if self.approved is None else int(self.approved),
            "ops_hash": self.ops_hash,
            "status": self.status,
            "verified": None if self.verified is None else int(self.verified),
            "error": self.error,
        }


def _format_validation(e: ValidationError) -> str:
    """Compact, model-friendly message (no input echo), so the LLM can fix its call."""
    parts = [f"{'.'.join(map(str, err['loc'])) or '<args>'}: {err['msg']}" for err in e.errors()]
    return ("invalid arguments: " + "; ".join(parts))[:_ERROR_CAP]


class Executor:
    def __init__(
        self,
        registry: ToolRegistry,
        settings: Settings,
        audit: AuditLog,
        approver: Approver,
        *,
        cancel: CancelToken | None = None,
        timeout_s: float = 60.0,
        desktop: Callable[[], DesktopAdapter] | None = None,
        ghost_pids: frozenset[int] | None = None,
    ) -> None:
        self.registry = registry
        self.audit = audit
        self.approver = approver
        self.cancel = cancel or CancelToken()
        self._roots = tuple(settings.allowed_roots)
        self._denied = (settings.data_dir,)  # holds the audit DB
        self._timeout_s = timeout_s
        self._data_dir = settings.data_dir
        # Lazy: the desktop adapter is built only when a desktop tool needs it.
        self._desktop = desktop or get_adapter
        # This process and its ancestors: the desktop policy never allows input into them.
        self._ghost_pids = process_chain() if ghost_pids is None else ghost_pids | {os.getpid()}

    def _context(self, decided: dict[str, str] | None = None) -> ToolContext:
        return ToolContext(
            roots=self._roots,
            cancel=self.cancel,
            deadline=time.monotonic() + self._timeout_s,
            denied=self._denied,
            decided=decided or {},
            data_dir=self._data_dir,
            desktop_factory=self._desktop,
            ghost_pids=self._ghost_pids,
        )

    # -- public -------------------------------------------------------------------------

    def execute(
        self, tool_name: str, raw_args: str | dict[str, Any], *, caller: Caller
    ) -> Observation:
        started = time.monotonic()
        call = _Call(caller=caller, tool=tool_name)
        try:
            call.args_json = raw_args if isinstance(raw_args, str) else _dump(raw_args)
            obs = self._execute(call, raw_args)
        except Exception as e:  # last line of defence: the contract is "never raises"
            log.exception("executor internal error")
            call.status, call.error = "error", f"internal error: {type(e).__name__}: {e}"
            obs = Observation(ok=False, tool=tool_name, status="error", error=call.error)
        except BaseException:
            # Ctrl+C and friends propagate, but the audit row is still finished (finally).
            call.status, call.error = "cancelled", "interrupted"
            raise
        finally:
            self._write_audit(call, started)
        return obs.model_copy(update={"audit_id": call.row_id})

    def _write_audit(self, call: _Call, started: float) -> None:
        fields = call.fields() | {"duration_ms": int((time.monotonic() - started) * 1000)}
        try:
            if call.row_id is None:
                call.row_id = self.audit.record(**fields)
            else:
                self.audit.update(call.row_id, **fields)
        except Exception:
            # The action (if any) already happened; all we can do is say so loudly.
            log.exception("audit write failed", extra={"tool": call.tool})

    # -- pipeline -----------------------------------------------------------------------

    def _fail(self, call: _Call, status: Status, error: str, **data: Any) -> Observation:
        call.status, call.error = status, error
        return Observation(ok=False, tool=call.tool, status=status, error=error, data=data)

    def _execute(self, call: _Call, raw_args: str | dict[str, Any]) -> Observation:
        # 1. look up
        tool = self.registry.get(call.tool)
        if tool is None:
            decision = decide(None, None, self._context())
            return self._deny(call, decision)
        call.risk = int(tool.risk)

        # 2. validate
        try:
            if isinstance(raw_args, str):
                args = tool.args_model.model_validate_json(raw_args)
            else:
                args = tool.args_model.model_validate(raw_args)
        except ValidationError as e:
            return self._fail(call, "invalid", _format_validation(e))

        # 3. policy
        decision = decide(tool, args, self._context())
        call.decision, call.reason = decision.verdict.value, decision.reason
        if decision.verdict is Verdict.DENY:
            return self._deny(call, decision)

        # 4. approval, bound to the exact resolved operations
        if decision.verdict is Verdict.ASK:
            assert tool.describe is not None  # guaranteed for R2+ by Tool.__post_init__
            request = make_request(tool.name, tool.risk, tool.describe(args, decision.paths))
            call.ops_hash = request.ops_hash
            try:
                answer = self.approver.ask(request)
            except Exception as e:
                call.approved = False
                return self._fail(call, "denied", f"approval failed: {type(e).__name__}: {e}")
            call.approved = answer.approved
            if not answer.approved:
                return self._fail(call, "denied", f"not approved: {answer.reason or 'denied'}")
            if answer.ops_hash != request.ops_hash:
                call.approved = False
                return self._fail(call, "denied", "approval does not match operations")
            # Re-resolve now: if anything moved since the prompt, the hash changes.
            decision = decide(tool, args, self._context())
            if (
                decision.verdict is not Verdict.ASK
                or make_request(tool.name, tool.risk, tool.describe(args, decision.paths)).ops_hash
                != request.ops_hash
            ):
                call.approved = False
                return self._fail(call, "denied", "approval does not match operations")

        if self.cancel.cancelled:
            return self._fail(call, "cancelled", "cancelled")

        # 5. audit before acting: mutating tools do not run unaudited (decision D12)
        if tool.risk >= RiskTier.R2:
            try:
                call.row_id = self.audit.record(**(call.fields() | {"status": "started"}))
            except Exception as e:
                log.exception("audit insert failed; refusing to run", extra={"tool": call.tool})
                return self._fail(
                    call, "error", f"audit log unavailable, refusing to run: {type(e).__name__}"
                )

        # 6-7. run and verify
        return self._run(call, tool, args, decision)

    def _deny(self, call: _Call, decision: Decision) -> Observation:
        call.decision, call.reason = decision.verdict.value, decision.reason
        return self._fail(call, "denied", f"denied: {decision.reason}")

    def _run(self, call: _Call, tool: Tool, args: BaseModel, decision: Decision) -> Observation:
        ctx = self._context(decision.paths)
        data: dict[str, Any] = {}
        try:
            data = tool.run(args, ctx)
        except Interrupted as e:
            obs = self._fail(call, "cancelled", e.reason)
            obs.data = e.data
            self._verify_partial(call, tool, args, ctx, obs)
            return obs
        except ToolError as e:
            obs = self._fail(call, "denied" if e.denied else "error", str(e))
            obs.data = e.data
            self._verify_partial(call, tool, args, ctx, obs)
            return obs
        except PathNotFound as e:
            return self._fail(call, "error", e.reason)
        except PathDenied as e:  # e.g. the path changed after approval: a security event
            return self._fail(call, "denied", f"denied: {e.reason}")
        except Exception as e:
            log.exception("tool crashed", extra={"tool": call.tool})
            return self._fail(call, "error", f"{type(e).__name__}: {e}"[:_ERROR_CAP])

        verified: bool | None = None
        if tool.verify is not None:
            try:
                check = tool.verify(args, data, ctx)
            except Exception as e:
                check = None
                verified, detail = False, f"verification crashed: {type(e).__name__}: {e}"
            else:
                detail = check.detail if check else ""
                verified = None if check is None else check.ok
            call.verified = verified
            if verified is False:
                call.status, call.error = "error", f"verification failed: {detail}"
                return Observation(
                    ok=False,
                    tool=call.tool,
                    status="error",
                    data=data,
                    error=call.error,
                    verified=False,
                )
        call.status = "ok"
        return Observation(ok=True, tool=call.tool, status="ok", data=data, verified=verified)

    def _verify_partial(
        self, call: _Call, tool: Tool, args: BaseModel, ctx: ToolContext, obs: Observation
    ) -> None:
        """After a failed or cancelled batch, still check what *was* done."""
        if tool.verify is None or not obs.data:
            return
        try:
            check = tool.verify(args, obs.data, ctx)
        except Exception:
            log.exception("partial verification crashed", extra={"tool": call.tool})
            obs.verified = call.verified = False
            return
        if check is not None:
            obs.verified = call.verified = check.ok


def _dump(args: Any) -> str:
    try:
        return json.dumps(args, default=str)
    except (TypeError, ValueError):  # e.g. a circular reference from an in-process caller
        return repr(args)[:_ERROR_CAP]
