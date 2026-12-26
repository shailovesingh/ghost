"""The executor: the one and only way to run a tool.

    validate -> policy -> approve -> audit(started) -> run -> verify -> audit(final)

Every call, whoever makes it (CLI, tests, the agent), ends with exactly one audit row and an
`Observation`. Exceptions never escape `execute()`.

The pipeline has two halves, so that a caller can pause between them (the agent's graph, Phase 4):

    prepare(tool, args)   validate -> policy -> a final answer (denied, invalid), "ready" or a
                          request that needs the owner's answer
    ... the caller asks the owner (`ask`) ...
    commit(prepared)      policy again -> compare the hash -> audit(started) -> run -> verify

`execute()` is `prepare` + `ask` + `commit`. What was prepared, and the owner's answer, live only
in this object's memory (`hold`/`take`): they are used once and never saved anywhere, so a saved
"yes" (a checkpoint, a database) opens nothing (decision D33).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ValidationError

from ghost import documents, folders
from ghost.config import Settings
from ghost.memory import MemoryStore
from ghost.platform import process_chain
from ghost.security.approval import (
    ApprovalRequest,
    ApprovalResult,
    Approver,
    make_request,
    printable,
)
from ghost.security.browser import navigation_allowed
from ghost.security.paths import PathDenied, PathNotFound
from ghost.security.policy import Decision, Verdict, decide
from ghost.services.store import Services
from ghost.storage import AuditLog
from ghost.tools import web as web_tools
from ghost.tools.base import (
    MCP_CALL,
    TRUSTED_CALLERS,
    WEB_SEARCH,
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
    reads_private_data,
)
from ghost.tools.browser import BrowserSession, WebState
from ghost.tools.desktop import DesktopAdapter, get_adapter

if TYPE_CHECKING:  # `ghost.llm` imports the OpenAI SDK, which commands like `ghost info` never need
    from ghost.llm import VisionReply

__all__ = ["CancelToken", "Executor", "Prepared"]

log = logging.getLogger("ghost.executor")

Caller = Literal["cli", "ui", "agent", "test"]
_ERROR_CAP = 2000
# Ghost's refusal after the owner's yes (A275): the model and the owner read it
_CHANGED = (
    "the files or the page changed while the question was open, so nothing was done; "
    "a new call shows the new state"
)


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
    task_id: str | None = None  # the agent's task and the call's number in it (Phase 4)
    call_id: str | None = None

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
            "task_id": self.task_id,
            "call_id": self.call_id,
        }


@dataclass
class Prepared:
    """A call after the first half: either finished (`final`), ready to run, or waiting for the
    owner's answer (`request`). Kept in the executor's memory only; never serialised."""

    call: _Call
    started: float
    tool: Tool | None = None
    args: BaseModel | None = None
    decision: Decision | None = None
    request: ApprovalRequest | None = None  # set: the owner must say yes before it runs
    final: Observation | None = None  # set: nothing more to do (denied, invalid)
    answer: ApprovalResult | None = None
    ask_error: str | None = None  # the approver itself failed
    waited: float = 0.0  # seconds spent waiting for the owner
    held: bool = False  # kept across a pause: the policy is asked again before it runs
    ran: bool = False  # the tool was started (set just before it runs): it may have changed things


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
        vision: Callable[[bytes, str, str], VisionReply] | None = None,
        search: Callable[[str, Callable[[], None]], list[dict[str, str]]] | None = None,
        services: Services | None = None,
        reader: documents.Reader | None = None,
    ) -> None:
        self.registry = registry
        self.audit = audit
        self.approver = approver
        self.cancel = cancel or CancelToken()
        # `.env` plus the folders the owner added (D64), read now: a change counts from the next
        # task. Public: the agent's prompt names them.
        roots, self.folder_notes = folders.effective(settings)
        self.roots = tuple(path for path, _ in roots)
        for note in self.folder_notes:
            log.warning("%s", printable(note))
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
        # The call that waits for the owner's answer while the agent's graph is paused (one).
        self._held: tuple[str, Prepared] | None = None
        # The browser's per-task state (approved sites, the private-data flag, the session). The
        # session is built lazily, and `playwright` is imported only then: with GHOST_BROWSER off
        # it never is. `browser` replaces the factory (tests only: a constructor parameter).
        self.web = WebState(enabled=settings.browser, factory=browser or self._default_browser)
        # PDF, Word and Excel are read in the reader box only (D80). `reader` replaces it (tests).
        self._reader = reader or documents.box_reader(settings.data_dir, settings.sandbox)
        # Web search (D65): the key stays in this closure, in this process. `search` replaces the
        # real service (tests only).
        # Where the words of a search that no prompt showed are printed, before it is sent (A189).
        # The host that runs the agent sets it; nothing the box sends reaches it.
        self.announce: Callable[[str], None] = log.warning
        key = settings.tavily_api_key
        if settings.web_search and (search or key):
            self.web.search_service = web_tools.TAVILY
            self.web.searcher = search or partial(web_tools.search, key.get_secret_value())
        # Connected services (9c): the tokens stay in this process and are masked from the start.
        self.mcp = services or Services(settings.data_dir)
        self.mcp.register_secrets()
        # `LLM.describe` of the real model, only if GHOST_VISION is on (D42): without it the policy
        # refuses every tool that uploads a picture and no vision request can be built.
        self.vision_calls = 0  # pictures sent and the tokens they cost, for the task report
        self.vision_tokens = 0
        self._vision = self._counted(vision) if vision is not None and settings.vision else None
        self._vision_model = settings.vision_model
        # Memory (Phase 7): one store, only with GHOST_MEMORY on. Off, or a file that cannot be
        # opened: `None`, `memory.db` is not touched and the policy refuses every memory tool.
        self.memory: MemoryStore | None = None
        self.memory_error: str | None = None
        if settings.memory:
            try:
                self.memory = MemoryStore(settings.data_dir, settings.secret_values())
            except (sqlite3.Error, OSError) as e:
                log.exception("memory.db could not be opened: memory is off for this run")
                self.memory_error = f"{type(e).__name__}: {e}"
        # Where an agent's reads are sent, for the approval text (D21).
        url = settings.llm_base_url
        self._llm_host = (url.host or "?") + (f":{url.port}" if url.port not in (80, 443) else "")

    def _counted(
        self, send: Callable[[bytes, str, str], VisionReply]
    ) -> Callable[[bytes, str, str], VisionReply]:
        """The same function, adding what each answer cost to the vision totals (a request that
        fails has no answer, so it adds nothing)."""

        def counted(png: bytes, question: str, system: str) -> VisionReply:
            reply = send(png, question, system)
            self.vision_calls += 1
            self.vision_tokens += reply.usage.total_tokens
            return reply

        return counted

    def _default_browser(self) -> BrowserSession:
        try:
            from ghost.tools.browser.session import PlaywrightSession
        except ImportError:
            raise ToolError("the browser needs Playwright: run `uv sync`") from None
        # The window may go only where the owner approved (D39); asked for every document request.
        return PlaywrightSession(
            self._data_dir / "browser",
            allow=lambda url: navigation_allowed(url, self.web.approved, self.web.click_sites),
        )

    def end_task(self) -> None:
        """A task ends (or starts): forget its approved sites and the private-data flag and close
        the browser, so nothing leaks into the next task. Never raises."""
        self.web.end_task()

    def _context(
        self,
        caller: str,
        decided: dict[str, str] | None = None,
        task_id: str | None = None,
        approved: tuple[str, ...] = (),
    ) -> ToolContext:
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
            vision=self._vision,
            memory=self.memory,
            mcp=self.mcp,
            audit=self.audit,
            task_id=task_id,
            documents=self._reader,
            approved=approved,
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
        if tool.uploads_image:  # D43: say what leaves, where to, and to which model
            model = self._vision_model
            ops.append(f"the picture will be sent to {self._llm_host} (vision model {model!r})")
        elif decision.egress:
            # a read sends what it read; a browser step sends the page it ends up on
            what = (
                "the content read" if tool.risk <= RiskTier.R1 else "the text of the resulting page"
            )
            if tool.name == WEB_SEARCH:
                what = "the search results"
            elif tool.name == MCP_CALL:
                what = "the service's answer"
            ops.append(f"{what} will be sent to {self._llm_host} (the LLM provider)")
        source = "" if call.caller in TRUSTED_CALLERS else "the AI agent"
        return make_request(tool.name, tool.risk, ops, source, operations)

    # -- public -------------------------------------------------------------------------

    def execute(
        self,
        tool_name: str,
        raw_args: str | dict[str, Any],
        *,
        caller: Caller,
        task_id: str | None = None,
        call_id: str | None = None,
    ) -> Observation:
        """Both halves in one call, asking the owner in between. Never raises (Ctrl+C aside)."""
        prepared = self.prepare(
            tool_name, raw_args, caller=caller, task_id=task_id, call_id=call_id
        )
        if prepared.final is not None:
            return prepared.final
        try:
            if prepared.request is not None:
                self.ask(prepared)
        except BaseException:
            self.abandon(prepared)  # Ctrl+C at the prompt: the call still gets its audit row
            raise
        return self.commit(prepared)

    def prepare(
        self,
        tool_name: str,
        raw_args: str | dict[str, Any],
        *,
        caller: Caller,
        task_id: str | None = None,
        call_id: str | None = None,
    ) -> Prepared:
        """First half: validate and decide. Changes nothing on the computer. A call that ends here
        (denied, invalid) already has its audit row and its answer in `final`."""
        started = time.monotonic()
        call = _Call(caller=caller, tool=tool_name, task_id=task_id, call_id=call_id)
        prepared = Prepared(call, started)
        try:
            call.args_json = raw_args if isinstance(raw_args, str) else _dump(raw_args)
            self._prepare(prepared, raw_args)
        except Exception as e:  # last line of defence: the contract is "never raises"
            log.exception("executor internal error")
            call.status, call.error = "error", f"internal error: {type(e).__name__}: {e}"
            prepared.final = Observation(ok=False, tool=tool_name, status="error", error=call.error)
        except BaseException:
            call.status, call.error = "cancelled", "interrupted"
            self._write_audit(call, started)
            raise
        if prepared.final is not None:
            self._write_audit(call, started)
            prepared.final = prepared.final.model_copy(update={"audit_id": call.row_id})
        return prepared

    def ask(self, prepared: Prepared) -> None:
        """Show the request to the approver and keep its answer in `prepared`."""
        assert prepared.request is not None
        start = time.monotonic()
        try:
            prepared.answer = self.approver.ask(prepared.request)
        except Exception as e:
            prepared.ask_error = f"approval failed: {type(e).__name__}: {e}"
        finally:
            prepared.waited += time.monotonic() - start

    def commit(self, prepared: Prepared) -> Observation:
        """Second half: decide again, check the owner's answer, audit, run, verify, audit. A call
        that needed an answer and has none is denied. Never raises (Ctrl+C aside)."""
        call = prepared.call
        if prepared.final is not None:
            return prepared.final
        try:
            obs = self._commit(prepared)
        except Exception as e:
            log.exception("executor internal error")
            call.status, call.error = "error", f"internal error: {type(e).__name__}: {e}"
            obs = Observation(ok=False, tool=call.tool, status="error", error=call.error)
        except BaseException:
            # Ctrl+C and friends propagate, but the audit row is still finished (finally).
            call.status, call.error = "cancelled", "interrupted"
            raise
        finally:
            self._write_audit(call, prepared.started)
        prepared.final = obs = obs.model_copy(update={"audit_id": call.row_id})
        return obs

    def abandon(self, prepared: Prepared) -> None:
        """The call will not be committed (Ctrl+C at the prompt): it gets its audit row."""
        if prepared.final is None:
            prepared.call.status, prepared.call.error = "cancelled", "interrupted"
            self._write_audit(prepared.call, prepared.started)
            prepared.final = Observation(
                ok=False, tool=prepared.call.tool, status="cancelled", error="interrupted"
            )

    # -- the pause: what is waiting for an answer is kept here, once --------------------

    def hold(self, prepared: Prepared) -> str:
        """Keep a prepared call across a pause; returns the token that names it. One call at a
        time: holding another forgets the first. The token is useless in another process."""
        token = secrets.token_hex(8)
        prepared.held = True
        self._held = (token, prepared)
        return token

    def holds(self, token: object) -> bool:
        return self._held is not None and isinstance(token, str) and self._held[0] == token

    def take(self, token: object) -> Prepared | None:
        """The held call, once (single use). None for an unknown, used or forged token."""
        if not self.holds(token):
            return None
        assert self._held is not None
        _, prepared = self._held
        self._held = None
        return prepared

    def peek(self, token: object) -> Prepared | None:
        return self._held[1] if self.holds(token) and self._held else None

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

    def _prepare(self, prepared: Prepared, raw_args: str | dict[str, Any]) -> None:
        call = prepared.call
        # 1. look up
        tool = self.registry.get(call.tool)
        if tool is None:
            decision = decide(None, None, self._context(call.caller))
            prepared.final = self._deny(call, decision)
            return
        call.risk = int(tool.risk)
        prepared.tool = tool

        # 2. validate
        try:
            if isinstance(raw_args, str):
                args = tool.args_model.model_validate_json(raw_args)
            else:
                args = tool.args_model.model_validate(raw_args)
        except ValidationError as e:
            prepared.final = self._fail(call, "invalid", _format_validation(e))
            return
        prepared.args = args

        # 3. policy
        try:
            decision = decide(tool, args, self._context(call.caller))
        except Interrupted as e:  # Stop or the deadline while a rule's list was made (A263)
            prepared.final = self._fail(call, "cancelled", f"{e.reason}: nothing was changed")
            return
        except ToolError as e:  # a rule that gives no list (a clash, too many files): a mistake
            prepared.final = self._fail(call, "error", f"not run: {e}"[:_ERROR_CAP])
            return
        prepared.decision = decision
        call.decision, call.reason = decision.verdict.value, decision.reason
        if decision.verdict is Verdict.DENY:
            prepared.final = self._deny(call, decision)
        elif decision.verdict is Verdict.ASK:
            # R2+ tools always have `describe` (Tool.__post_init__); an R1 read asked for the
            # agent has one too, or the policy would have denied it.
            try:
                prepared.request = self._request(call, tool, args, decision)
            except (ToolError, PathDenied, OSError) as e:
                # `describe` reads the target of a write: what cannot be shown is not asked.
                # An ordinary mistake (no such file, already there) is an error, not a denial
                # (A169); "not run: " says so to the red-team checker.
                if isinstance(e, PathNotFound) or (isinstance(e, ToolError) and not e.denied):
                    why = e.reason if isinstance(e, PathNotFound) else str(e)
                    prepared.final = self._fail(call, "error", f"not run: {why}"[:_ERROR_CAP])
                    return
                reason = e.reason if isinstance(e, PathDenied) else str(e)
                prepared.final = self._deny(call, Decision(Verdict.DENY, reason))
                return
            call.ops_hash = prepared.request.ops_hash

    def _commit(self, prepared: Prepared) -> Observation:
        call, tool, args, decision = prepared.call, prepared.tool, prepared.args, prepared.decision
        assert tool is not None and args is not None and decision is not None

        # 4. approval, bound to the exact resolved operations
        request = prepared.request
        if request is not None:
            if prepared.ask_error is not None:
                call.approved = False
                return self._fail(call, "denied", prepared.ask_error)
            answer = prepared.answer
            if answer is None:  # nobody asked: fail closed
                call.approved = False
                return self._fail(call, "denied", "not approved: no answer was given")
            call.approved = answer.approved
            if not answer.approved:
                call.denied_by = "timeout" if answer.unattended else "user"
                return self._fail(call, "denied", f"not approved: {answer.reason or 'denied'}")
            if answer.ops_hash != request.ops_hash:
                call.approved = False
                return self._fail(call, "denied", "approval does not match operations")
            # Re-resolve now: if anything moved since the prompt, the hash changes.
            try:
                decision = decide(tool, args, self._context(call.caller))
                same = (
                    decision.verdict is Verdict.ASK
                    and self._request(call, tool, args, decision).ops_hash == request.ops_hash
                )
            except Interrupted as e:  # not a changed list: the owner's yes stays on record (A263)
                return self._fail(call, "cancelled", f"{e.reason}: nothing was changed")
            except (ToolError, PathDenied, OSError):  # e.g. the file is gone or unreadable now
                same = False
            if not same:
                call.approved = False
                return self._fail(call, "denied", _CHANGED)
        elif prepared.held:
            # A call that needed no answer waited between the halves: decide again.
            decision = decide(tool, args, self._context(call.caller))
            call.decision, call.reason = decision.verdict.value, decision.reason
            if decision.verdict is not Verdict.ALLOW:
                return self._deny(call, decision)

        if self.cancel.cancelled:
            return self._fail(call, "cancelled", "cancelled")

        # 5. audit before acting: mutating tools, reads that needed approval and everything that
        # leaves for a search service (asked or not, D65) do not run unaudited (decision D12)
        searches = tool.name == WEB_SEARCH
        if tool.risk >= RiskTier.R2 or decision.verdict is Verdict.ASK or searches:
            try:
                call.row_id = self.audit.record(**(call.fields() | {"status": "started"}))
            except Exception as e:
                log.exception("audit insert failed; refusing to run", extra={"tool": call.tool})
                return self._fail(
                    call, "error", f"audit log unavailable, refusing to run: {type(e).__name__}"
                )

        # The owner said yes to this exact text: the sites it opens count as approved (D27), and
        # the sites a click prompt named may be gone to while this click runs (D39). First, what
        # the page started while the owner read the prompt is decided under the old rules (A101).
        # The click's permission ends with the click, whatever happens (A99).
        is_browser = tool.name.startswith("browser.")
        if is_browser:
            self.web.drain()
        self.web.approved.update(decision.approves)
        if is_browser:
            self.web.click_urls = decision.click_named
        if searches:
            # Only here is the task's one approval set: after a yes to the prompt that was shown
            # (the hash was checked above). Counted before it is sent.
            self.web.search_approved = self.web.search_approved or request is not None
            self.web.searches += 1
            if request is None:  # no prompt showed these words: the host does, first (A189)
                self.announce(
                    f"web search, not asked again, sending to {self.web.search_service}: "
                    f"{printable(args.query)}"  # type: ignore[attr-defined]
                )

        # 6-7. run and verify
        prepared.ran = True
        try:
            return self._run(call, tool, args, decision, request.ops if request else ())
        finally:
            if is_browser:
                self.web.click_urls = ()

    def _deny(self, call: _Call, decision: Decision) -> Observation:
        call.decision, call.reason = decision.verdict.value, decision.reason
        return self._fail(call, "denied", f"denied: {decision.reason}")

    def _run(
        self,
        call: _Call,
        tool: Tool,
        args: BaseModel,
        decision: Decision,
        approved: tuple[str, ...] = (),
    ) -> Observation:
        ctx = self._context(call.caller, decision.paths, call.task_id, approved)
        data: dict[str, Any] = {}
        if reads_private_data(tool.name, tool.risk, getattr(args, "service", None)):
            # D29: from here on this task has read private content (file text, window contents).
            # Set before the read runs, so a read that fails halfway but returned data counts too.
            self.web.private_read = True
        try:
            data = tool.run(args, ctx)
        except Interrupted as e:
            obs = self._fail(call, "cancelled", str(e))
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

        if isinstance(notice := data.get("notice"), str):  # a tool's note goes into the record too
            call.reason = f"{call.reason}; {notice}"[:_ERROR_CAP]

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
