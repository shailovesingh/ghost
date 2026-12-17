"""System information. A plain function in Phase 0; registered as an R0 tool in Phase 1a."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel

from ghost.platform import PlatformInfo, detect_platform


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
