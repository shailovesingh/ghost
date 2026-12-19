"""Command-line entry point: `ghost <command>` or `python -m ghost <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress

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
            "desktop_apps": settings.desktop_apps,
            "browser": settings.browser,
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
    print(f"  Desktop apps: {', '.join(c['desktop_apps']) or '(none: no desktop input)'}")
    print(f"  Browser:   {'on (GHOST_BROWSER)' if c['browser'] else 'off'}")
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


@contextmanager
def _ctrl_c_cancels(cancel: CancelToken) -> Iterator[None]:
    """The first Ctrl+C sets the cancel token (work stops at its next checkpoint); a second one
    raises KeyboardInterrupt to stop at once."""

    def on_sigint(signum: int, frame: object) -> None:
        if cancel.cancelled:
            raise KeyboardInterrupt
        cancel.cancel()

    in_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, on_sigint) if in_main else None
    try:
        yield
    finally:
        if in_main:
            signal.signal(signal.SIGINT, previous)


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
    try:
        with _ctrl_c_cancels(cancel):
            obs = executor.execute(name, raw_json, caller="cli")
        print(obs.model_dump_json(indent=2))  # before closing: closing can take a moment
    finally:
        executor.end_task()  # a browser opened by this call is closed again
    if obs.ok:
        return 0
    return 3 if obs.status == "denied" else 1


def _make_llm(settings: Settings):  # -> LLM, or None after printing why not
    from ghost.llm import LLM, LLMError  # lazy: importing the SDK is slow and `info` needs none

    try:
        return LLM(settings)
    except LLMError as e:
        print(f"Cannot use the model: {e}", file=sys.stderr)
        return None


def _llm_check(settings: Settings) -> int:
    from ghost.agent.check import run_check

    llm = _make_llm(settings)
    if llm is None:
        return 2
    print(f"Checking tool calling with {llm.model} at {settings.llm_base_url.host} ...")
    ok = run_check(llm, default_registry())
    print("llm-check: " + ("passed" if ok else "FAILED"))
    return 0 if ok else 1


def _do(settings: Settings, secret: str, task: str) -> int:
    """Run a task with the agent loop. Every tool call still goes through the executor."""
    from ghost.agent.loop import format_report, run_task
    from ghost.agent.messages import agent_tool_names

    for stream in (sys.stdout, sys.stderr):  # file names can hold characters a console lacks
        with suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    if not settings.allowed_roots and not settings.browser:
        print(
            "GHOST_ALLOWED_ROOTS is empty, so the agent could not touch any file. "
            'Set it first, for example GHOST_ALLOWED_ROOTS=["C:/Users/you/scratch"], '
            "or turn the browser on with GHOST_BROWSER=true.",
            file=sys.stderr,
        )
        return 2
    llm = _make_llm(settings)
    if llm is None:
        return 2
    registry = default_registry()
    cancel = CancelToken()
    executor = Executor(
        registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db", [secret]),
        CliApprover(cancel=cancel),
        cancel=cancel,
        agent_tools=agent_tool_names(registry, settings),
    )
    desktop = ", ".join(sorted(executor.desktop_apps)) or "off"
    browser = "on (visible window, empty profile)" if settings.browser else "off"
    print(
        f"Ghost agent: model {llm.model} at {settings.llm_base_url.host}; "
        f"{len(executor.agent_tools)} tools; desktop apps: {desktop}; browser: {browser}.\n"
        "File text and window contents are sent to that provider only after you approve each "
        "read. Pages of a site you approved, and file and folder names, are sent without "
        "asking. Ctrl+C stops it.",
        file=sys.stderr,
    )
    with _ctrl_c_cancels(cancel):
        result = run_task(task, llm, executor, registry)
    print(format_report(result))
    return result.exit_code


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
    do = sub.add_parser(
        "do",
        help="give the agent a task (it asks before changes and before file reads; pages of "
        "approved sites and file names go to the provider without asking)",
    )
    do.add_argument("task", help="what to do, in plain language")
    sub.add_parser("llm-check", help="check that the model can call tools (two small requests)")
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
    if args.command == "do":
        return _do(settings, secret, args.task)
    if args.command == "llm-check":
        return _llm_check(settings)
    if args.command == "audit":
        return _audit(settings, secret, args.limit)
    return 1  # unreachable: argparse enforces known commands


if __name__ == "__main__":
    sys.exit(main())
