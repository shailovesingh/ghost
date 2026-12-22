"""The adapter for platforms without a desktop implementation yet (Linux until Phase 1c, WSL,
headless sessions): every call fails with a clear message instead of crashing."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ghost.tools.base import ToolError

# The protocol's methods. Kept in step with `DesktopAdapter` by a test.
METHODS = (
    "monitors",
    "dpi_awareness",
    "windows",
    "window",
    "ui_tree",
    "element",
    "element_at",
    "screenshot",
    "stacking",
    "grab",
    "focus",
    "foreground",
    "invoke",
    "click",
    "set_value",
    "type_text",
    "read_value",
)


class UnsupportedAdapter:
    def __init__(self, note: str) -> None:
        self.note = note

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in METHODS:
            raise AttributeError(name)

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise ToolError(f"desktop tools need Phase 1c on this platform: {self.note}")

        return refuse
