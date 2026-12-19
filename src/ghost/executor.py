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
from ghost.security.approval import ApprovalRequest, Approver, make_request
from ghost.security.paths import PathDenied, PathNotFound
from ghost.security.policy import Decision, Verdict, decide
from ghost.storage import AuditLog
from ghost.tools.base import (
    TRUSTED_CALLERS,
    CancelToken,
    DeniedBy,
    Interrupted,
    Observation,
    RiskTier,
    Status,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
)
from ghost.tools.browser import BrowserSession, WebState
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
    denied_by: DeniedBy | None = None  # set by whoever refuses; "policy" is the default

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
        agent_tools: frozenset[str] = frozenset(),
        browser: Callable[[], BrowserSession] | None = None,
    ) -> None:
        self.registry = registry
        self.audit = audit
        self.approver = approver
        self.cancel = cancel or CancelToken()
        self.roots = tuple(settings.allowed_roots)  # public: the agent's prompt names them
        self._denied = (settings.data_dir,)  # holds the audit DB
        self._timeout_s = timeout_s
        self._data_dir = settings.data_dir
        # Lazy: the desktop adapter is built only when a desktop tool needs it.
        self._desktop = desktop or get_adapter
        # This process and its ancestors: the desktop policy never allows input into them.
        self._ghost_pids = process_chain() if ghost_pids is None else ghost_pids | {os.getpid()}
        self.desktop_apps = frozenset(settings.desktop_apps)
        # What the agent may call; anything else it names is denied by the policy (default: none).
        self.agent_tools = agent_tools
        # The browser's per-task state (approved sites, the private-data flag, the session). The
        # session is built lazily, and `playwright` is imported only then: with GHOST_BROWSER off
        # it never is. `browser` replaces the factory (tests only: a constructor parameter).
        self.web = WebState(enabled=settings.browser, factory=browser or self._default_browser)
        # Where an agent's reads are sent, for the approval text (D21).
        url = settings.llm_base_url
        self._llm_host = (url.host or "?") + (f":{url.port}" if url.port not in (80, 443) else "")

    def _default_browser(self) -> BrowserSession:
        try:
            from ghost.tools.browser.session import PlaywrightSession
        except ImportError:
            raise ToolError("the browser needs Playwright: run `uv sync`") from None
        return PlaywrightSession(self._data_dir / "browser")

    def end_task(self) -> None:
        """A task ends (or starts): forget its approved sites and the private-data flag and close
        the browser, so nothing leaks into the next task. Never raises."""
        self.web.end_task()

    def _context(self, caller: str, decided: dict[str, str] | None = None) -> ToolContext:
        return ToolContext(
            roots=self.roots,
            cancel=self.cancel,
            deadline=time.monotonic() + self._timeout_s,
            caller=caller,
            denied=self._denied,
            decided=decided or {},
            data_dir=self._data_dir,
            desktop_factory=self._desktop,
            ghost_pids=self._ghost_pids,
            desktop_apps=self.desktop_apps,
            agent_tools=self.agent_tools,
            web=self.web,
        )

    def _request(
        self, call: _Call, tool: Tool, args: BaseModel, decision: Decision
    ) -> ApprovalRequest:
        """The approval request for this decision. Built the same way before and after the
        prompt, so the binding hash covers exactly what is shown (including where reads go)."""
        assert tool.describe is not None  # R2+ by Tool.__post_init__; agent R1 by the policy
        ops = list(tool.describe(args, decision.paths))
        # before the note about where a read goes; a browser step's lines are one operation
        operations = 1 if tool.single_operation else len(ops)
        if decision.egress:
            # a read sends what it read; a browser step sends the page it ends up on
            what = (
                "the content read" if tool.risk <= RiskTier.R1 else "the text of the resulting page"
            )
            ops.append(f"{what} will be sent to {self._llm_host} (the LLM provider)")
        source = "" if call.caller in TRUSTED_CALLERS else "the AI agent"
        return make_request(tool.name, tool.risk, ops, source, operations)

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
        denied_by = (call.denied_by or "policy") if status == "denied" else None
        return Observation(
            ok=False, tool=call.tool, status=status, error=error, data=data, denied_by=denied_by
        )

    def _execute(self, call: _Call, raw_args: str | dict[str, Any]) -> Observation:
        # 1. look up
        tool = self.registry.get(call.tool)
        if tool is None:
            decision = decide(None, None, self._context(call.caller))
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
        decision = decide(tool, args, self._context(call.caller))
        call.decision, call.reason = decision.verdict.value, decision.reason
        if decision.verdict is Verdict.DENY:
            return self._deny(call, decision)

        # 4. approval, bound to the exact resolved operations
        if decision.verdict is Verdict.ASK:
            # R2+ tools always have `describe` (Tool.__post_init__); an R1 read asked for the
            # agent has one too, or the policy would have denied it.
            request = self._request(call, tool, args, decision)
            call.ops_hash = request.ops_hash
            try:
                answer = self.approver.ask(request)
            except Exception as e:
                call.approved = False
                return self._fail(call, "denied", f"approval failed: {type(e).__name__}: {e}")
            call.approved = answer.approved
            if not answer.approved:
                call.denied_by = "timeout" if answer.unattended else "user"
                return self._fail(call, "denied", f"not approved: {answer.reason or 'denied'}")
            if answer.ops_hash != request.ops_hash:
                call.approved = False
                return self._fail(call, "denied", "approval does not match operations")
            # Re-resolve now: if anything moved since the prompt, the hash changes.
            decision = decide(tool, args, self._context(call.caller))
            if (
                decision.verdict is not Verdict.ASK
                or self._request(call, tool, args, decision).ops_hash != request.ops_hash
            ):
                call.approved = False
                return self._fail(call, "denied", "approval does not match operations")

        if self.cancel.cancelled:
            return self._fail(call, "cancelled", "cancelled")

        # 5. audit before acting: mutating tools, and reads that needed approval, do not run
        # unaudited (decision D12)
        if tool.risk >= RiskTier.R2 or decision.verdict is Verdict.ASK:
            try:
                call.row_id = self.audit.record(**(call.fields() | {"status": "started"}))
            except Exception as e:
                log.exception("audit insert failed; refusing to run", extra={"tool": call.tool})
                return self._fail(
                    call, "error", f"audit log unavailable, refusing to run: {type(e).__name__}"
                )

        # The owner said yes to this exact text: the sites it opens count as approved (D27).
        self.web.approved.update(decision.approves)

        # 6-7. run and verify
        return self._run(call, tool, args, decision)

    def _deny(self, call: _Call, decision: Decision) -> Observation:
        call.decision, call.reason = decision.verdict.value, decision.reason
        return self._fail(call, "denied", f"denied: {decision.reason}")

    def _run(self, call: _Call, tool: Tool, args: BaseModel, decision: Decision) -> Observation:
        ctx = self._context(call.caller, decision.paths)
        data: dict[str, Any] = {}
        if tool.risk == RiskTier.R1 and not tool.name.startswith("browser."):
            # D29: from here on this task has read private content (file text, window contents).
            # Set before the read runs, so a read that fails halfway but returned data counts too.
            self.web.private_read = True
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
