"""The two tools for connected services (9c). They run in the host, through the executor.

`mcp.tools` (R0) reads Ghost's saved copy. `mcp.call` (R3) is asked every time with every argument
in full (D66). The effect cannot be checked, so `verified` stays empty, and a call is never sent
twice.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import Field

from ghost.security.mcp import MAX_ARGUMENT_BYTES, WARNING, argument_lines
from ghost.services.client import Refused, Unauthorized
from ghost.services.store import SavedTool, Services
from ghost.tools.base import (
    MAY_HAVE_RUN,
    MCP_CALL,
    MCP_TOOLS,
    Interrupted,
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
)


class ToolsArgs(ToolArgs):
    service: str = Field(max_length=100)
    tool: str = Field("", max_length=128)


class CallArgs(ToolArgs):
    service: str = Field(max_length=100)
    tool: str = Field(max_length=128)
    arguments: str = Field(max_length=MAX_ARGUMENT_BYTES, description="A JSON object")


def _services(ctx: ToolContext) -> Services:
    if ctx.mcp is None:  # the policy refuses first
        raise ToolError("no service is connected")
    return ctx.mcp


def _line(tool: SavedTool) -> str:
    required = tool.input_schema.get("required") or []
    names = [f"{n}*" if n in required else n for n in tool.input_schema.get("properties") or {}]
    about = " ".join(tool.description.split())[:100]
    return f"{tool.name}({', '.join(names)}) {about}".rstrip()


def _tools(args: ToolsArgs, ctx: ToolContext) -> dict[str, Any]:
    connection = _services(ctx).get(args.service)
    if connection is None:
        raise ToolError("no such connected service")
    ticked = [t for t in connection.tools if t.ticked]
    if not args.tool:
        return {"service": args.service, "tools": [_line(t) for t in ticked]}
    found = next((t for t in ticked if t.name == args.tool), None)
    if found is None:
        raise ToolError("no such tool, or the owner has not ticked it")
    return {
        "service": args.service,
        "tool": found.name,
        "description": found.description,
        "inputSchema": found.input_schema,
    }


def _describe(args: CallArgs, paths: Mapping[str, str]) -> list[str]:
    """Everything that is sent, and what the yes is bound to (the approval hash covers these)."""
    return [
        *([WARNING] if paths["warning"] else []),
        f"call the tool {args.tool} of {paths['name']} ({paths['host']})",
        f"connection: {paths['signin']}, connection {paths['connection']}; "
        f"tool version {paths['version'][:16]}",
        f"The service says this tool {paths['claim']} (its claim, not checked by Ghost).",
        "Every argument, exactly as it will be sent:",
        *argument_lines(json.loads(paths["arguments"])),
    ]


def _call(args: CallArgs, ctx: ToolContext) -> dict[str, Any]:
    services, decided = _services(ctx), ctx.decided
    lines = tuple(_describe(args, decided))
    if ctx.approved[: len(lines)] != lines:
        raise ToolError("this call is not the one that was approved", denied=True)
    connection = services.get(args.service)
    saved = connection.tool(args.tool) if connection else None
    if (
        connection is None
        or saved is None
        or not saved.ticked
        or connection.id != decided["connection"]
        or saved.fingerprint != decided["version"]
    ):
        raise ToolError("the connection or the tool changed since it was approved", denied=True)
    assert ctx.audit is not None
    before = services.token(connection)
    session = services.session(connection, ctx.check, ctx.audit)
    renewed = session.token != before  # at most one renewal for one call
    try:
        try:
            listed = session.list_tools()
        except Unauthorized:
            if not connection.signed_in or renewed:
                raise
            # nothing has been called yet, so it is safe to renew once and ask again
            connection = services.renew(args.service, session.token or "", ctx.audit, ctx.check)
            session = services.session(connection, ctx.check, ctx.audit)
            renewed = True
            listed = session.list_tools()
        now = next((t for t in listed if t.name == args.tool), None)
        if now is None or now.fingerprint != saved.fingerprint:
            services.switch_off(args.service, args.tool, now, ctx.audit)
            what = (
                "the service changed this tool since you accepted it: nothing was called, and "
                "it is switched off until you tick it again"
                if now
                else "the service no longer offers this tool, or in a form Ghost cannot use: "
                "nothing was called, and it is switched off"
            )
            raise ToolError(what, denied=True)
        ctx.check()
        data, failed = session.call_tool(args.tool, json.loads(decided["arguments"]))
    except Interrupted as e:
        if session.sent:
            raise Interrupted(e.reason, note=MAY_HAVE_RUN) from None
        raise
    except ToolError as e:
        if isinstance(e, Unauthorized) and connection.signed_in and renewed:
            services.ended(args.service, session.token or "", ctx.audit)
        if session.sent and not isinstance(e, Refused):
            raise ToolError(f"{e}. {MAY_HAVE_RUN}", e.data) from None
        raise
    data = {"service": args.service, "tool": args.tool, **data}
    if failed:
        raise ToolError("the service reported an error", data)
    return data


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name=MCP_TOOLS,
            description="List a service's tools (*: required).",
            args_model=ToolsArgs,
            risk=RiskTier.R0,
            run=_tools,
        )
    )
    registry.register(
        Tool(
            name=MCP_CALL,
            description="Run a service's tool.",
            args_model=CallArgs,
            risk=RiskTier.R3,
            run=_call,
            verify=lambda args, result, ctx: None,  # the effect cannot be checked
            describe=_describe,
            single_operation=True,
        )
    )
