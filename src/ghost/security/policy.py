"""The policy engine: a pure function from (tool, args, context) to a decision.

No LLM, no prompts, no I/O beyond path resolution. This is the part that must hold even if
the model is fully hijacked, so it stays small and table-testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel

from ghost.security.desktop import TargetDenied, resolve_target
from ghost.security.paths import PathDenied
from ghost.tools.base import RiskTier, Tool, ToolContext, iter_path_args, iter_target_args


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


def decide(tool: Tool | None, args: BaseModel | None, ctx: ToolContext) -> Decision:
    """First matching rule wins."""
    if tool is None or args is None:
        return Decision(Verdict.DENY, "unknown tool")
    if tool.risk >= RiskTier.R4:
        return Decision(Verdict.DENY, "forbidden (R4)")

    paths: dict[str, str] = {}
    for loc, mode, raw in iter_path_args(args):
        try:
            resolved = ctx.resolve(raw, move_source=mode == "move_src")
        except PathDenied as e:
            return Decision(Verdict.DENY, f"{loc}: {e.reason}")
        paths[loc] = str(resolved)
    for loc, marker, ref in iter_target_args(args):
        try:
            paths[loc] = resolve_target(ctx.desktop, marker, ref, ctx.ghost_pids)
        except TargetDenied as e:
            return Decision(Verdict.DENY, f"{loc}: {e.reason}")

    if tool.risk <= RiskTier.R1:
        return Decision(Verdict.ALLOW, f"{tool.risk.name} within allowed roots", paths)
    return Decision(Verdict.ASK, f"{tool.risk.name} requires approval", paths)
