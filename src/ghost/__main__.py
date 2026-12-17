"""Command-line entry point: `ghost <command>` or `python -m ghost <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from ghost import __version__
from ghost.config import Settings, get_settings
from ghost.log import setup_logging
from ghost.tools.system import system_info

log = logging.getLogger("ghost")


def _info(settings: Settings, as_json: bool) -> int:
    info = system_info(settings.allowed_roots)
    report = {
        "ghost_version": __version__,
        "system": info.model_dump(mode="json"),
        "config": {
            "env": settings.env,
            "log_level": settings.log_level,
            "llm_base_url": str(settings.llm_base_url),
            "agent_model": settings.agent_model,
            "vision_model": settings.vision_model,
            # Never print the key itself, only whether it is configured.
            "groq_api_key": "set" if settings.groq_api_key else "not set",
            "data_dir": str(settings.data_dir),
            "allowed_roots": [str(p) for p in settings.allowed_roots],
        },
    }
    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    p = info.platform
    print(f"Ghost {__version__}")
    print(f"  OS:        {p.os_version}  (python {p.python_version})")
    print(f"  Session:   {p.session}" + (f" / {p.desktop}" if p.desktop else ""))
    if p.is_wsl:
        print("  WSL:       yes")
    for m in p.monitors or []:
        primary = " primary" if m.primary else ""
        print(
            f"  Monitor {m.index}: {m.width}x{m.height} physical at ({m.x},{m.y}),"
            f" scale {m.scale:.0%}{primary}"
        )
    print(f"  Desktop:   {p.desktop_adapter or 'none'}  ({p.desktop_note})")
    for d in info.disks:
        print(f"  Disk:      {d.path}  {d.free_gb} GB free of {d.total_gb} GB")
    c = report["config"]
    print(f"  Models:    agent={c['agent_model']}  vision={c['vision_model']}")
    print(f"  API key:   {c['groq_api_key']}")
    print(f"  Data dir:  {c['data_dir']}")
    print(f"  Allowed:   {', '.join(c['allowed_roots']) or '(none)'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ghost", description="Personal AI computer agent")
    parser.add_argument("--version", action="version", version=f"ghost {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    info = sub.add_parser("info", help="show platform and configuration diagnostics")
    info.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    try:
        settings = get_settings()
    except ValidationError as e:
        print(f"Invalid configuration (check your environment / .env):\n{e}", file=sys.stderr)
        return 2

    secret = settings.groq_api_key.get_secret_value() if settings.groq_api_key else ""
    setup_logging(settings.log_level, secrets=[secret])
    log.debug("starting", extra={"command": args.command})

    if args.command == "info":
        return _info(settings, args.json)
    return 1  # unreachable: argparse enforces known commands


if __name__ == "__main__":
    sys.exit(main())
