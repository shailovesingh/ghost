"""Command-line entry point: `ghost <command>` or `python -m ghost <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from collections.abc import Sequence

from pydantic import ValidationError

from ghost import __version__
from ghost.config import Settings, get_settings
from ghost.executor import CancelToken, Executor
from ghost.log import setup_logging
from ghost.security.approval import CliApprover
from ghost.storage import AuditLog
from ghost.tools import default_registry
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


def _tools() -> int:
    for tool in default_registry().all():
        print(f"{tool.name:<22} {tool.risk.name}  {tool.description}")
    return 0


def _audit(settings: Settings, secret: str, limit: int) -> int:
    for row in AuditLog(settings.data_dir / "ghost.db", [secret]).latest(limit):
        verified = {None: "-", 0: "no", 1: "yes"}[row["verified"]]
        print(
            f"#{row['id']} {row['ts']} {row['caller']:<5} {row['tool']:<22} {row['status']:<9}"
            f" decision={row['decision']} approved={row['approved']} verified={verified}"
            + (f" error={row['error']}" if row["error"] else "")
        )
    return 0


def _run_tool(settings: Settings, secret: str, name: str, raw_json: str) -> int:
    """Run one tool through the full executor path, asking for approval on the terminal."""
    cancel = CancelToken()
    executor = Executor(
        default_registry(),
        settings,
        AuditLog(settings.data_dir / "ghost.db", [secret]),
        CliApprover(cancel=cancel),
        cancel=cancel,
    )

    def on_sigint(signum: int, frame: object) -> None:
        if cancel.cancelled:  # second Ctrl+C: stop waiting for cooperative cancellation
            raise KeyboardInterrupt
        cancel.cancel()

    in_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, on_sigint) if in_main else None
    try:
        obs = executor.execute(name, raw_json, caller="cli")
    finally:
        if in_main:
            signal.signal(signal.SIGINT, previous)
    print(obs.model_dump_json(indent=2))
    if obs.ok:
        return 0
    return 3 if obs.status == "denied" else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ghost", description="Personal AI computer agent")
    parser.add_argument("--version", action="version", version=f"ghost {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    info = sub.add_parser("info", help="show platform and configuration diagnostics")
    info.add_argument("--json", action="store_true", help="machine-readable output")
    sub.add_parser("tools", help="list the available tools and their risk tiers")
    run = sub.add_parser("run-tool", help="run one tool through the executor (asks to approve)")
    run.add_argument("name", help="tool name, e.g. fs.move")
    run.add_argument("json_args", help="arguments as a JSON object")
    audit = sub.add_parser("audit", help="show the latest audit log rows")
    audit.add_argument("--limit", type=int, default=20)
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
    if args.command == "tools":
        return _tools()
    if args.command == "run-tool":
        return _run_tool(settings, secret, args.name, args.json_args)
    if args.command == "audit":
        return _audit(settings, secret, args.limit)
    return 1  # unreachable: argparse enforces known commands


if __name__ == "__main__":
    sys.exit(main())
