"""System information: a plain function (used by `ghost info`) and the R0 tool `sys.info`."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ghost.platform import PlatformInfo, detect_platform
from ghost.tools.base import RiskTier, Tool, ToolArgs, ToolContext, ToolRegistry


class DiskUsage(BaseModel):
    path: str
    total_gb: float
    free_gb: float


class SystemInfo(BaseModel):
    platform: PlatformInfo
    cpu_count: int | None
    disks: list[DiskUsage]


def system_info(paths: Iterable[Path] = ()) -> SystemInfo:
    """Platform details plus free space for the home dir and the given paths."""
    disks = []
    for p in dict.fromkeys([Path.home(), *paths]):  # dedupe, keep order
        usage = shutil.disk_usage(p)
        disks.append(
            DiskUsage(
                path=str(p),
                total_gb=round(usage.total / 1e9, 1),
                free_gb=round(usage.free / 1e9, 1),
            )
        )
    return SystemInfo(platform=detect_platform(), cpu_count=os.cpu_count(), disks=disks)


class NoArgs(ToolArgs):
    pass


def _run(args: NoArgs, ctx: ToolContext) -> dict[str, Any]:
    return system_info(ctx.roots).model_dump(mode="json")


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool("sys.info", "Platform, monitors and disk space.", NoArgs, RiskTier.R0, _run)
    )
