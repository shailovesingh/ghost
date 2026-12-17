from __future__ import annotations

from ghost.tools.base import ToolRegistry


def default_registry() -> ToolRegistry:
    """All built-in tools."""
    from ghost.tools import filesystem, system

    registry = ToolRegistry()
    system.register(registry)
    filesystem.register(registry)
    return registry
