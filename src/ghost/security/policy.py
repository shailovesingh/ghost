"""The policy engine: a pure function from (tool, args, context) to a decision.

No LLM, no prompts, no I/O beyond path resolution (and, for a tool given a rule, the folder
listing its `expand` makes: names and file times only). This is the part that must hold even if
the model is fully hijacked, so it stays small and table-testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel

from ghost.security.browser import WebDenied, current_page, resolve_web, tool_denial
from ghost.security.desktop import TargetDenied, resolve_target
from ghost.security.mcp import McpDenied, resolve_call
from ghost.security.paths import PathDenied, many_paths
from ghost.tools.base import (
    MCP_CALL,
    WEB_SEARCH,
    RiskTier,
    Tool,
    ToolContext,
    iter_path_args,
    iter_target_args,
    iter_web_args,
)
from ghost.tools.browser import MAX_SEARCHES

# The memory tools' names. This module never imports `ghost.memory` and never reads what is stored:
# a preference is text for the model, not a permission (D51). It only asks whether there is a store.
_MEMORY_TOOLS = ("memory.", "history.")


class Verdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    # Every FsPath, WindowRef and ElementRef argument as resolved now: location -> the resolved
    # path, or the identity line of the desktop target. The approval text is built from these,
    # and the tool re-resolves just before acting and compares (`ToolContext.decided`).
    paths: dict[str, str] = field(default_factory=dict)
    # True when what the tool reads will be sent to the LLM provider (an agent's R1 read): the
    # approval text must say so (decision D21).
    egress: bool = False
    # Sites this decision approves once the owner says yes (an `open` or a `follow_link`): the
    # executor adds them to the task's approved sites (decision D27).
    approves: tuple[str, ...] = ()
    # The addresses an approved click prompt names: the browser window may go to their sites for
    # that one click, until the next browser action (D39).
    click_named: tuple[str, ...] = ()


def _decide_search(ctx: ToolContext, agent: bool) -> Decision:
    """D65: nothing leaves after private data was read; at most `MAX_SEARCHES` a task; the first
    one is asked of every caller, and its yes covers the rest."""
    web = ctx.web
    if web is None or web.searcher is None:
        return Decision(
            Verdict.DENY,
            "web search is off: it needs GHOST_TAVILY_API_KEY, and GHOST_WEB_SEARCH not false",
        )
    if web.private_read:
        return Decision(
            Verdict.DENY,
            "this task has read file text or window contents (or replies to one that had): "
            "nothing may be sent to the web. Search first, then read files; or start a new chat",
        )
    if web.searches >= MAX_SEARCHES:
        return Decision(Verdict.DENY, f"at most {MAX_SEARCHES} searches in one task")
    paths = {"service": web.search_service}  # what the question names and the tool checks
    if web.search_approved:
        return Decision(Verdict.ALLOW, "a web search was approved for this task", paths)
    return Decision(Verdict.ASK, "a web search requires approval", paths, egress=agent)


def _decide_call(args: BaseModel, ctx: ToolContext, agent: bool) -> Decision:
    """D66: a call to a connected service is always asked, of every caller, also after private
    data was read; the question then warns."""
    assert ctx.mcp is not None
    try:
        paths = resolve_call(ctx.mcp, args.service, args.tool, args.arguments)  # type: ignore[attr-defined]
    except McpDenied as e:
        return Decision(Verdict.DENY, e.reason)
    paths["warning"] = "1" if ctx.web is None or ctx.web.private_read else ""
    return Decision(Verdict.ASK, "a call to a service is always asked", paths, egress=agent)


def decide(tool: Tool | None, args: BaseModel | None, ctx: ToolContext) -> Decision:
    """First matching rule wins.

    The caller matters (`ctx.caller`): a person at the keyboard (`cli`, `test`) or the model.
    Anything that is not clearly a person is treated as the model, which is the strict side.
    This runs more than once per call (before and after approval), and the desktop tools run the
    target rules again just before acting; all of them read the caller from the same context.
    """
    if tool is None or args is None:
        return Decision(Verdict.DENY, "unknown tool")
    if tool.risk >= RiskTier.R4:
        return Decision(Verdict.DENY, "forbidden (R4)")
    agent = ctx.is_agent
    if agent and tool.name not in ctx.agent_tools:
        return Decision(Verdict.DENY, "this tool is not available to the agent")

    if tool.uploads_image and ctx.vision is None:  # D42: pictures are off unless GHOST_VISION is on
        return Decision(Verdict.DENY, "pictures are off (GHOST_VISION is not on)")

    if tool.name.startswith(_MEMORY_TOOLS) and ctx.memory is None:  # D50: off means off
        return Decision(Verdict.DENY, "memory is off (GHOST_MEMORY is not on)")

    if reason := tool_denial(tool.name, ctx.web):  # the browser is off, or private data was read
        return Decision(Verdict.DENY, reason)

    if tool.name.startswith("mcp."):
        if ctx.mcp is None:
            return Decision(Verdict.DENY, "no service is connected")
        if tool.name == MCP_CALL:
            return _decide_call(args, ctx, agent)

    if tool.name == WEB_SEARCH:  # no paths, targets or addresses: its own rules only
        return _decide_search(ctx, agent)

    paths: dict[str, str] = {}
    with many_paths():
        for loc, mode, raw in iter_path_args(args):
            try:
                resolved = ctx.resolve(raw, move_source=mode == "move_src", write=mode != "read")
            except PathDenied as e:
                return Decision(Verdict.DENY, f"{loc}: {e.reason}")
            paths[loc] = str(resolved)
        # D79: the paths a rule gives pass the same check as the ones written in the arguments
        if tool.expand is not None:
            plan, facts = tool.expand(args, ctx, paths)
            for loc, mode, raw in iter_path_args(plan, "plan."):
                try:
                    resolved = ctx.resolve(
                        raw, move_source=mode == "move_src", write=mode != "read"
                    )
                except PathDenied as e:
                    return Decision(Verdict.DENY, f"{raw!r}: {e.reason}")
                paths[loc] = str(resolved)
            paths |= facts
    for loc, marker, ref in iter_target_args(args):
        try:
            paths[loc] = resolve_target(
                ctx.desktop, marker, ref, ctx.ghost_pids, agent=agent, apps=ctx.desktop_apps
            )
        except TargetDenied as e:
            return Decision(Verdict.DENY, f"{loc}: {e.reason}")

    approves: list[str] = []
    named: list[str] = []
    for loc, web_marker, web_value in iter_web_args(args):
        try:
            resolved = resolve_web(ctx.web, web_marker, web_value)
        except WebDenied as e:
            return Decision(Verdict.DENY, f"{loc}: {e.reason}")
        paths[loc] = resolved.identity
        if resolved.approves:
            approves.append(resolved.approves)
        named += resolved.named

    is_browser = tool.name.startswith("browser.")
    if is_browser and tool.risk <= RiskTier.R1:
        # D27: reading the page that is open needs no new question, but only on a site the owner
        # approved, checked on the live page (it can have moved since the last call), for everyone.
        try:
            current_page(ctx.web)
        except WebDenied as e:
            return Decision(Verdict.DENY, e.reason)
        return Decision(Verdict.ALLOW, "R1 read of a site the owner approved", paths)

    if tool.uploads_image:
        # D43: a picture of the screen goes to a cloud model, so it is asked for EVERY caller, a
        # person at the CLI included, and that comes before the rule that lets a person read.
        return Decision(
            Verdict.ASK, "a picture goes to the vision model: always asked", paths, egress=True
        )
    if tool.risk <= RiskTier.R0 or (tool.risk == RiskTier.R1 and not agent):
        return Decision(Verdict.ALLOW, f"{tool.risk.name} within allowed roots", paths)
    if tool.risk == RiskTier.R1:
        # D21: what the agent reads goes to the LLM provider, so every content read is asked.
        if tool.describe is None:  # nothing to show in the prompt: refuse rather than ask blind
            return Decision(Verdict.DENY, "an agent read needs a description for the approval")
        return Decision(Verdict.ASK, "R1 read for the agent requires approval", paths, egress=True)
    # A browser step that loads a page sends the page's text to the provider (when the agent asked).
    return Decision(
        Verdict.ASK,
        f"{tool.risk.name} requires approval",
        paths,
        egress=agent and tool.sends_page_text,
        approves=tuple(approves),
        click_named=tuple(named),
    )
