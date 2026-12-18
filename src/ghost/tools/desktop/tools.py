"""The `desktop.*` tools. Platform-neutral: they call only the `DesktopAdapter`.

Reads (R0/R1) run straight away. Every input tool (R2) follows the same three steps:

1. the policy resolves the `WindowRef`/`ElementRef` and applies the deny rules (security/desktop);
2. the user approves the identity line of the target and, for text, the full escaped text;
3. just before acting the tool looks the target up *again*, applies the deny rules to it once
   more, and refuses if its identity line differs from the approved one ("changed since it was
   approved"); then it acts, then verifies.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from ghost.security.desktop import (
    TargetDenied,
    check_target,
    describe_target,
    lookup_target,
    readable_process,
)
from ghost.tools.base import (
    DesktopAction,
    ElementRef,
    RiskTier,
    Tool,
    ToolArgs,
    ToolContext,
    ToolError,
    ToolRegistry,
    Verification,
    WindowRef,
)
from ghost.tools.desktop import ElementInfo, WindowInfo, is_target_or_inside, monitor_at
from ghost.tools.system import NoArgs

log = logging.getLogger(__name__)

SCREENSHOT_KEEP = 50
_SHOT_NAME = re.compile(r"^\d{8}T\d{12}Z\.png$")
_VERIFY_WAIT_S = 1.0  # typed text reaches the target's message queue asynchronously
_NOT_CHECKED = "effect not checked; observe with desktop.ui_tree"


# --- shared helpers ------------------------------------------------------------------------


def _window_view(w: WindowInfo, ctx: ToolContext) -> dict[str, Any]:
    """A window as the caller may see it. One a read rule refuses is shown only as a stub."""
    try:
        check_target(w, None, "read", ctx.ghost_pids)
    except TargetDenied:
        return {"ref": w.ref, "process_name": w.process_name, "hidden": True}
    return w.model_dump(mode="json")


def _element_view(e: ElementInfo) -> dict[str, Any]:
    data = e.model_dump(mode="json", exclude={"ancestor_refs"})
    if e.is_password:  # belt and braces: the adapter already leaves it out
        data["value"] = None
    return data


def _recheck(
    ctx: ToolContext,
    loc: str,
    kind: Literal["window", "element"],
    ref: str,
    action: DesktopAction,
):
    """Look the target up again: apply the deny rules to what is there *now* and compare it
    with what was approved (decision D14 binding). The identity line does not carry every
    property the rules read (file browser, class chain, password), so the rules run again."""
    adapter = ctx.desktop()
    window, element = lookup_target(adapter, kind, ref)  # ToolError if it is gone
    try:
        check_target(window, element, action, ctx.ghost_pids)
    except TargetDenied as e:
        raise ToolError(f"{kind} is now denied: {e}", denied=True) from None
    if ctx.decided.get(loc) != describe_target(window, element):
        raise ToolError(f"{kind} changed since it was approved", denied=True)
    return adapter, window, element


def _poll(ctx: ToolContext, ref: str, accept) -> Verification | None:
    """Read the element back until `accept(value)` holds (or the wait runs out)."""
    adapter = ctx.desktop()
    end = time.monotonic() + _VERIFY_WAIT_S
    while True:
        value = adapter.read_value(ref)
        if value is None:
            return None  # not readable (a password, or no Value/Text pattern): cannot verify
        if accept(value):
            return Verification(ok=True, detail="read back matches")
        if time.monotonic() >= end:
            return Verification(ok=False, detail="read back does not match what was written")
        time.sleep(0.1)


def _check_text(text: str, allowed: str) -> str:
    bad = sorted({c for c in text if not c.isprintable() and c not in allowed})
    if bad:
        raise ValueError(f"control characters are not allowed: {[ascii(c) for c in bad]}")
    return text


# --- desktop.screen_info (R0) --------------------------------------------------------------


def _screen_info(args: NoArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter = ctx.desktop()
    foreground = adapter.foreground()
    return {
        "adapter": type(adapter).__name__,
        "dpi_awareness": adapter.dpi_awareness(),
        "monitors": [m.model_dump(mode="json") for m in adapter.monitors()],
        "foreground": _window_view(foreground, ctx) if foreground else None,
    }


# --- desktop.list_windows (R1) -------------------------------------------------------------


class ListWindowsArgs(ToolArgs):
    limit: int = Field(100, ge=1, le=200)


def _list_windows(args: ListWindowsArgs, ctx: ToolContext) -> dict[str, Any]:
    windows = ctx.desktop().windows()
    ctx.check()
    return {
        "windows": [_window_view(w, ctx) for w in windows[: args.limit]],
        "truncated": len(windows) > args.limit,
    }


# --- desktop.ui_tree (R1) ------------------------------------------------------------------


class UiTreeArgs(ToolArgs):
    window: WindowRef.read
    max_depth: int = Field(4, ge=1, le=8)
    max_nodes: int = Field(200, ge=1, le=500)


def _ui_tree(args: UiTreeArgs, ctx: ToolContext) -> dict[str, Any]:
    # Ask for one more than the cap: an extra node proves the tree was cut off.
    nodes = ctx.desktop().ui_tree(args.window, args.max_depth, args.max_nodes + 1, ctx.check)
    return {
        "window": args.window,
        "nodes": [_element_view(n) for n in nodes[: args.max_nodes]],
        "truncated": len(nodes) > args.max_nodes,
    }


# --- desktop.screenshot (R1) ---------------------------------------------------------------


class ScreenshotArgs(ToolArgs):
    monitor: int | None = Field(None, ge=0, le=31)
    window: WindowRef.read | None = None

    @model_validator(mode="after")
    def _one_target(self) -> ScreenshotArgs:
        if self.monitor is not None and self.window is not None:
            raise ValueError("give a monitor or a window, not both")
        return self


def prune_screenshots(folder: Path, keep: int = SCREENSHOT_KEEP) -> list[str]:
    """Delete all but the newest `keep` Ghost screenshots in `folder` (Ghost's own data, never
    user files: only names this module generates are touched). Returns the deleted names."""
    files = sorted(p for p in folder.iterdir() if _SHOT_NAME.match(p.name) and p.is_file())
    deleted = []
    for old in files[: max(0, len(files) - keep)]:
        try:
            old.unlink()
            deleted.append(old.name)
        except OSError:
            log.warning("could not delete old screenshot", extra={"file": old.name})
    return deleted


def _screenshot(args: ScreenshotArgs, ctx: ToolContext) -> dict[str, Any]:
    if ctx.data_dir is None:
        raise ToolError("no data directory is configured for screenshots")
    adapter = ctx.desktop()
    monitor = args.monitor
    if monitor is None and args.window is None:
        monitors = adapter.monitors()
        monitor = next((m.index for m in monitors if m.primary), 0 if monitors else None)
    folder = ctx.data_dir / "screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%f')}Z.png"
    shot = adapter.screenshot(monitor, args.window, dest)
    prune_screenshots(folder)
    return shot.model_dump(mode="json") | {"local_only": True}


# --- desktop.focus_window (R2) -------------------------------------------------------------


class FocusArgs(ToolArgs):
    window: WindowRef.focus


def _focus(args: FocusArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter, _, _ = _recheck(ctx, "window", "window", args.window, "focus")
    adapter.focus(args.window)
    return {"window": args.window}


def _verify_focus(args: FocusArgs, result: dict[str, Any], ctx: ToolContext) -> Verification:
    foreground = ctx.desktop().foreground()
    ok = foreground is not None and foreground.ref == args.window
    return Verification(
        ok=ok,
        detail="window is in the foreground"
        if ok
        else "Windows did not bring the window to the foreground (focus rules)",
    )


def _describe_focus(args: FocusArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"focus (bring to the foreground) {paths['window']}"]


# --- desktop.invoke / desktop.click (R2) ---------------------------------------------------


class InvokeArgs(ToolArgs):
    element: ElementRef.invoke


def _usable(element: ElementInfo) -> None:
    if not element.enabled:
        raise ToolError("element is disabled")


def _invoke(args: InvokeArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter, _, element = _recheck(ctx, "element", "element", args.element, "invoke")
    _usable(element)
    if "invoke" not in element.patterns:
        raise ToolError("element does not support Invoke; use desktop.click")
    adapter.invoke(args.element)
    return {"element": args.element, "effect": _NOT_CHECKED}


def _describe_invoke(args: InvokeArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"invoke (UI Automation Invoke) {paths['element']}"]


class ClickArgs(ToolArgs):
    element: ElementRef.click


def _describe_cover(hit: ElementInfo | None) -> str:
    """Say what is on top without echoing its (untrusted, possibly secret) name: only its
    control type, and its process unless that is one the read rules hide."""
    if hit is None:
        return "nothing"
    owner = f" of {hit.process_name!r}" if readable_process(hit.process_name) else ""
    return f"another {hit.control_type} element{owner}"


def _click(args: ClickArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter, _, element = _recheck(ctx, "element", "element", args.element, "click")
    _usable(element)
    if element.rect.empty:
        raise ToolError("element has no on-screen area")
    x, y = element.rect.centre
    if monitor_at(x, y, adapter.monitors()) is None:
        raise ToolError("element is off every monitor (off-screen or minimised); not clicking")
    # Occlusion: whatever is at that point must be the target or inside it, otherwise the click
    # would land on a different control (a popup, an overlapping window).
    hit = adapter.element_at(x, y)
    if not is_target_or_inside(hit, element.ref):
        raise ToolError(
            f"the click point ({x},{y}) is covered by {_describe_cover(hit)}; not clicking"
        )
    adapter.click(args.element, x, y)  # the adapter checks this same point again
    return {"element": args.element, "point": [x, y], "effect": _NOT_CHECKED}


def _describe_click(args: ClickArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"left-click at the centre of {paths['element']}"]


def _no_check(args: Any, result: dict[str, Any], ctx: ToolContext) -> Verification | None:
    """D18: the effect of a click or invoke can't be checked generically, so say so."""
    return None


# --- desktop.set_value / desktop.type_text (R2) --------------------------------------------


class SetValueArgs(ToolArgs):
    element: ElementRef.set_value
    text: str = Field(min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def _plain(cls, v: str) -> str:
        return _check_text(v, "\n\t")


def _set_value(args: SetValueArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter, _, element = _recheck(ctx, "element", "element", args.element, "set_value")
    _usable(element)
    if "value" not in element.patterns:
        raise ToolError("element has no Value pattern; use desktop.type_text")
    adapter.set_value(args.element, args.text)
    return {"element": args.element, "length": len(args.text)}


def _verify_set_value(
    args: SetValueArgs, result: dict[str, Any], ctx: ToolContext
) -> Verification | None:
    return _poll(ctx, args.element, lambda v: v == args.text)


def _describe_set_value(args: SetValueArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"set the value of {paths['element']} to {args.text!r}"]


class TypeTextArgs(ToolArgs):
    element: ElementRef.type_text
    text: str = Field(min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def _plain(cls, v: str) -> str:
        # Tab would move focus and Enter's meaning depends on the control; only \n is allowed
        # (typed as Enter), and the approval text shows it escaped.
        return _check_text(v, "\n")


def _type_text(args: TypeTextArgs, ctx: ToolContext) -> dict[str, Any]:
    adapter, _, element = _recheck(ctx, "element", "element", args.element, "type_text")
    _usable(element)
    if not element.focusable:
        raise ToolError("element cannot take keyboard focus; try desktop.set_value")
    typed = adapter.type_text(args.element, args.text, ctx)
    return {"element": args.element, "typed": typed, "total": len(args.text)}


def _verify_type_text(
    args: TypeTextArgs, result: dict[str, Any], ctx: ToolContext
) -> Verification | None:
    typed = result.get("typed", 0)
    if typed < len(args.text):  # a partial run (focus lost, cancelled): never "verified"
        return Verification(ok=False, detail=f"typed {typed} of {len(args.text)} characters")
    # Assumes the caret was at the end; text typed elsewhere reads back as a mismatch.
    return _poll(ctx, args.element, lambda v: v.endswith(args.text))


def _describe_type_text(args: TypeTextArgs, paths: Mapping[str, str]) -> list[str]:
    return [f"type {args.text!r} (literal text, 32 characters at a time) into {paths['element']}"]


# --- registration --------------------------------------------------------------------------


def register(registry: ToolRegistry) -> None:
    for tool in (
        Tool(
            "desktop.screen_info",
            "Monitors (physical pixels, scale), DPI awareness and the foreground window.",
            NoArgs,
            RiskTier.R0,
            _screen_info,
        ),
        Tool(
            "desktop.list_windows",
            "List visible top-level windows (ref, title, process, rect, monitor).",
            ListWindowsArgs,
            RiskTier.R1,
            _list_windows,
        ),
        Tool(
            "desktop.ui_tree",
            "The UI Automation tree of a window as a flat list of elements with refs, control "
            "types, names, rects, patterns and values. Refs are what the input tools take.",
            UiTreeArgs,
            RiskTier.R1,
            _ui_tree,
        ),
        Tool(
            "desktop.screenshot",
            "Save a PNG of a monitor (default: primary) or a window to Ghost's local data "
            "folder. The image never leaves this machine.",
            ScreenshotArgs,
            RiskTier.R1,
            _screenshot,
        ),
        Tool(
            "desktop.focus_window",
            "Bring a window to the foreground.",
            FocusArgs,
            RiskTier.R2,
            _focus,
            _verify_focus,
            _describe_focus,
        ),
        Tool(
            "desktop.invoke",
            "Invoke an element through UI Automation (a button press). Effect is not checked.",
            InvokeArgs,
            RiskTier.R2,
            _invoke,
            _no_check,
            _describe_invoke,
        ),
        Tool(
            "desktop.click",
            "Left-click the centre of an element, after checking nothing covers it. Effect is "
            "not checked.",
            ClickArgs,
            RiskTier.R2,
            _click,
            _no_check,
            _describe_click,
        ),
        Tool(
            "desktop.set_value",
            "Set an element's value through UI Automation (no focus needed); read back to verify.",
            SetValueArgs,
            RiskTier.R2,
            _set_value,
            _verify_set_value,
            _describe_set_value,
        ),
        Tool(
            "desktop.type_text",
            "Type literal text into an element, checking keyboard focus every 32 characters. "
            "Prefer desktop.set_value when the element has a Value pattern.",
            TypeTextArgs,
            RiskTier.R2,
            _type_text,
            _verify_type_text,
            _describe_type_text,
        ),
    ):
        registry.register(tool)
