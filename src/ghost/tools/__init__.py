from __future__ import annotations

from ghost.tools.base import ToolRegistry


def default_registry() -> ToolRegistry:
    """All built-in tools."""
    from ghost.tools import filesystem, many_files, mcp, system, trash, undo_tool, web
    from ghost.tools import memory as memory_tools
    from ghost.tools.browser import tools as browser
    from ghost.tools.desktop import tools as desktop

    registry = ToolRegistry()
    system.register(registry)
    filesystem.register(registry)
    many_files.register(registry)
    trash.register(registry)
    undo_tool.register(registry)
    desktop.register(registry)
    browser.register(registry)
    memory_tools.register(registry)
    web.register(registry)
    mcp.register(registry)
    return registry
