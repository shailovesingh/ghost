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
from typing import TextIO

from pydantic import ValidationError

from ghost import __version__
from ghost.config import Settings, get_settings
from ghost.executor import CancelToken, Executor
from ghost.log import setup_logging
from ghost.platform import STOP_KEY, register_stop_hotkey
from ghost.security.approval import Approver, CliApprover, printable
from ghost.storage import AuditLog
from ghost.tools import default_registry
from ghost.tools.base import Observation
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
            "vision": settings.vision,
            "memory": settings.memory,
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
    vision = f"on (GHOST_VISION, model {c['vision_model']})" if c["vision"] else "off"
    print(f"  Vision:    {vision}")
    memory = "on (GHOST_MEMORY; a preference is stored only after your y)" if c["memory"] else "off"
    print(f"  Memory:    {memory}")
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


@contextmanager
def _stop_key(cancel: CancelToken) -> Iterator[None]:
    """While a task runs, Ctrl+Alt+End works like the first Ctrl+C, from any program."""
    key = register_stop_hotkey(cancel.cancel)
    print(
        f"Stop key: {STOP_KEY} (or Ctrl+C)."
        if key.active
        else f"Stop key: not active ({key.note}); Ctrl+C still works.",
        file=sys.stderr,
    )
    try:
        yield
    finally:
        key.close()


def _lazy_vision(settings: Settings):  # -> a describe function that builds the model on use
    """For `run-tool`: the model is built when a picture is really about to be sent, so a missing
    key shows up as that tool's error and does not stop the other tools."""
    models: list = []

    def describe(png: bytes, question: str, system: str):
        from ghost.llm import LLM

        if not models:
            models.append(LLM(settings))  # raises LLMError("config") without a key
        return models[0].describe(png, question, system)

    return describe


def _run_tool(settings: Settings, secret: str, name: str, raw_json: str) -> int:
    """Run one tool through the full executor path, asking for approval on the terminal."""
    cancel = CancelToken()
    executor = Executor(
        default_registry(),
        settings,
        AuditLog(settings.data_dir / "ghost.db", [secret]),
        CliApprover(cancel=cancel),
        cancel=cancel,
        vision=_lazy_vision(settings) if settings.vision else None,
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


def _call(settings: Settings, secret: str, name: str, args: dict) -> tuple[Executor, Observation]:
    """One tool through the executor as `cli` (audited; asked where the tool is R2). The memory
    commands are thin wrappers around this: they decide nothing."""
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
            return executor, executor.execute(name, args, caller="cli")
    finally:
        executor.end_task()


def _failed(obs: Observation) -> int:
    error = obs.error or ""
    # the executor's own errors already start with the status ("denied: ..."): say it once (A134)
    said = error == obs.status or error.startswith(f"{obs.status}:")
    line = error if said else f"{obs.status}: {error}"
    print(printable(line), file=sys.stderr)
    return 3 if obs.status == "denied" else 1


def _memory(settings: Settings, secret: str, args: argparse.Namespace) -> int:
    action = args.memory_command
    if action == "add":
        _, obs = _call(settings, secret, "memory.remember", {"text": args.text})
        if not obs.ok:
            return _failed(obs)
        print(f"Saved as preference {obs.data['id']}. It is given to the model in every task.")
        return 0
    if action == "forget":
        if (args.id is None) == (not args.all):
            print("Name a preference number, or use --all.", file=sys.stderr)
            return 2
        _, obs = _call(settings, secret, "memory.forget", {"id": args.id, "all": args.all})
        if not obs.ok:
            return _failed(obs)
        print(f"Forgot {obs.data['deleted']} preference(s).")
        _report_not_clean(obs)
        return 0
    _, obs = _call(settings, secret, "memory.list", {})
    if not obs.ok:
        return _failed(obs)
    prefs = obs.data["preferences"]
    if not prefs:
        print('No preferences. Add one with: ghost memory add "<text>"')
    for p in prefs:
        print(f"[{p['id']}] {printable(p['text'])}  ({p['source']}, {printable(p['created'])})")
        if not p["in_prompt"]:
            print("    (too many for the prompt: the model does not get this one)")
    _report_damaged(obs)
    return 0


def _report_not_clean(obs: Observation) -> None:
    if obs.data.get("file_clean") is False:
        print(f"Warning: {obs.data['notice']}.", file=sys.stderr)


def _report_damaged(obs: Observation) -> None:
    if n := obs.data.get("skipped_damaged_rows"):
        print(f"{n} damaged row(s) in memory.db were skipped.", file=sys.stderr)


def _history(settings: Settings, secret: str, args: argparse.Namespace) -> int:
    action = args.history_command
    if action == "forget":
        if (args.id is None) == (not args.all):
            print("Name an entry number, or use --all.", file=sys.stderr)
            return 2
        _, obs = _call(settings, secret, "history.forget", {"id": args.id, "all": args.all})
        if not obs.ok:
            return _failed(obs)
        print(f"Forgot {obs.data['deleted']} history entr(y/ies).")
        _report_not_clean(obs)
        return 0
    query = args.words if action == "search" else ""
    limit = args.search_limit if action == "search" else args.limit
    _, obs = _call(settings, secret, "memory.search", {"query": query, "limit": limit})
    if not obs.ok:
        return _failed(obs)
    entries = obs.data["entries"]
    if not entries:
        print("No matching history." if query else "No history yet.")
    for e in entries:
        print(f"#{e['id']}  {printable(e['ended'])}  [{e['status']}]  {printable(e['task'])}")
        print("    Ghost's record:")
        for line in e["ghost_record"].splitlines():
            print(f"    {printable(line)}")
        if e["model_summary_unchecked"]:
            print("    The model's summary (its own claim, not checked by Ghost):")
            for line in e["model_summary_unchecked"].splitlines():
                print(f"    | {printable(line)}")
    _report_damaged(obs)
    return 0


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
    if settings.vision:
        from ghost.agent.check import run_vision_check

        print(f"Checking the vision model {settings.vision_model} (a made-up picture) ...")
        ok = run_vision_check(llm) and ok
    print("llm-check: " + ("passed" if ok else "FAILED"))
    return 0 if ok else 1


def _agent(
    settings: Settings,
    secret: str,
    *,
    cancel: CancelToken | None = None,
    approver: Approver | None = None,
):  # -> (llm, registry, executor, cancel) or None
    """What `do`, `resume` and `ui` share: the model, the registry and an executor that serves the
    agent (and so is the only way it acts). The approver is the console's unless the caller brings
    one (the UI's), together with the cancel token that approver waits on. None after printing why
    not."""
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
        return None
    llm = _make_llm(settings)
    if llm is None:
        return None
    registry = default_registry()
    cancel = cancel if cancel is not None else CancelToken()
    executor = Executor(
        registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db", [secret]),
        approver if approver is not None else CliApprover(cancel=cancel),
        cancel=cancel,
        agent_tools=agent_tool_names(registry, settings),
        vision=llm.describe if settings.vision else None,
    )
    desktop = ", ".join(sorted(executor.desktop_apps)) or "off"
    browser = "on (visible window, empty profile)" if settings.browser else "off"
    vision = f"on (model {settings.vision_model}, asked every time)" if settings.vision else "off"
    if executor.memory is not None:
        memory = "on (your approved preferences; history of finished tasks, on this computer)"
    else:
        memory = "off" if not settings.memory else f"off (memory.db: {executor.memory_error})"
    print(
        f"Ghost agent: model {llm.model} at {settings.llm_base_url.host}; "
        f"{len(executor.agent_tools)} tools; desktop apps: {desktop}; browser: {browser}; "
        f"vision: {vision}; memory: {memory}.\n"
        "File text and window contents are sent to that provider only after you approve each "
        "read. Pages of a site you approved, and file and folder names, are sent without "
        "asking. Ctrl+C stops it; a stopped task can be continued with `ghost resume`.",
        file=sys.stderr,
    )
    return llm, registry, executor, cancel


def _task_store(settings: Settings):  # -> TaskStore, or None after printing why not
    import sqlite3

    from ghost.agent.store import TaskStore

    try:
        return TaskStore(settings.data_dir)
    except sqlite3.DatabaseError:
        print(
            f"The file {settings.data_dir / 'tasks.db'} is damaged. Delete it (saved tasks are "
            "lost) and try again.",
            file=sys.stderr,
        )
        return None


def _do(settings: Settings, secret: str, task: str) -> int:
    """Run a task with the agent graph. Every tool call still goes through the executor."""
    setup = _agent(settings, secret)
    if setup is None:
        return 2
    llm, registry, executor, cancel = setup
    from ghost.agent.graph import forget_tasks, run_task
    from ghost.agent.record import format_report

    store = _task_store(settings)
    if store is None:
        return 2
    forget_tasks(store, store.expired())
    with _ctrl_c_cancels(cancel), _stop_key(cancel):
        result = run_task(
            task,
            llm,
            executor,
            registry,
            store=store,
            llm_url=str(settings.llm_base_url),
            llm_model=llm.model,
        )
    print(format_report(result))
    return result.exit_code


def _resume(settings: Settings, secret: str, task_id: str) -> int:
    setup = _agent(settings, secret)
    if setup is None:
        return 2
    llm, registry, executor, cancel = setup
    from ghost.agent.graph import CannotResume, forget_tasks, resume_task
    from ghost.agent.record import format_report

    store = _task_store(settings)
    if store is None:
        return 2
    forget_tasks(store, store.expired())
    try:
        with _ctrl_c_cancels(cancel), _stop_key(cancel):
            result = resume_task(
                task_id,
                llm,
                executor,
                registry,
                store,
                llm_url=str(settings.llm_base_url),
                llm_model=llm.model,
            )
    except CannotResume as e:
        print(f"Cannot resume: {e}", file=sys.stderr)
        return 2
    print(format_report(result))
    return result.exit_code


def _ui(settings: Settings, secret: str, open_browser: bool) -> int:
    """`ghost ui`: the same agent, asked and watched in a page on this computer (D46-D48)."""
    if _agent(settings, secret) is None:  # the same checks and messages as `ghost do`, at once
        return 2
    store = _task_store(settings)
    if store is None:
        return 2
    from ghost.agent.graph import forget_tasks, run_task
    from ghost.api.server import serve  # the only place fastapi and uvicorn are loaded

    forget_tasks(store, store.expired())

    def launch(task: str, cancel: CancelToken, approver: Approver, out: TextIO):
        setup = _agent(settings, secret, cancel=cancel, approver=approver)
        if setup is None:
            return None
        llm, registry, executor, _ = setup
        with _stop_key(cancel):  # Ctrl+Alt+End stops it from any program
            return run_task(
                task,
                llm,
                executor,
                registry,
                out=out,
                store=store,
                llm_url=str(settings.llm_base_url),
                llm_model=llm.model,
            )

    return serve(settings, launch, open_browser=open_browser)


def _tasks(settings: Settings) -> int:
    """List the saved tasks that can be resumed (no LangGraph needed for this)."""
    from ghost.agent.store import RETENTION_DAYS
    from ghost.security.approval import printable

    store = _task_store(settings)
    if store is None:
        return 2
    old = set(store.expired())
    rows = [r for r in store.all() if r.task_id not in old]
    if not rows and not old:
        print("No saved tasks.")
    for r in rows:
        if r.state == "running":
            why = "running now" if store.is_running(r.task_id) else "stopped without a message"
        else:
            why = r.reason or "stopped"
        print(f"{r.task_id}  {printable(r.updated)}  {printable(r.title)!r}  ({printable(why)})")
    if old:  # still in the file: the next `ghost do` or `ghost resume` deletes them (D35)
        print(
            f"{len(old)} task(s) older than {RETENTION_DAYS} days are waiting to be deleted: "
            f"`ghost forget {' '.join(sorted(old))}`"
        )
    return 0


def _forget(settings: Settings, ids: list[str], everything: bool) -> int:
    from ghost.agent.graph import forget_tasks
    from ghost.security.approval import printable

    store = _task_store(settings)
    if store is None:
        return 2
    if everything:
        ids = [r.task_id for r in store.all()]
    elif not ids:
        print("Name a task id, or use --all.", file=sys.stderr)
        return 2
    done = forget_tasks(store, ids)
    print(f"Deleted {len(done)} saved task(s).")
    skipped = [i for i in ids if i not in done]
    if skipped:
        names = ", ".join(printable(i[:40]) for i in skipped)
        print(f"Not deleted (unknown id, or running now): {names}", file=sys.stderr)
        return 1
    return 0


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
    resume = sub.add_parser("resume", help="continue a task that was stopped (see `ghost tasks`)")
    resume.add_argument("task_id")
    sub.add_parser("tasks", help="list saved tasks that can be resumed")
    forget = sub.add_parser("forget", help="delete saved tasks")
    forget.add_argument("task_ids", nargs="*", metavar="task_id")
    forget.add_argument("--all", action="store_true", help="delete every saved task")
    ui = sub.add_parser("ui", help="open the local page: give tasks, approve and stop in a browser")
    ui.add_argument(
        "--no-browser", action="store_true", help="only print the address, do not open a browser"
    )
    mem = sub.add_parser("memory", help="your standing preferences: list, add, forget")
    mem_sub = mem.add_subparsers(dest="memory_command")
    mem_add = mem_sub.add_parser("add", help="store one preference (you are asked to approve it)")
    mem_add.add_argument("text", help="the preference, one line, up to 300 characters")
    mem_forget = mem_sub.add_parser("forget", help="delete a preference for good")
    mem_forget.add_argument("id", type=int, nargs="?", help="the preference number")
    mem_forget.add_argument("--all", action="store_true", help="delete every preference")
    hist = sub.add_parser("history", help="finished tasks: list, search, forget")
    hist.add_argument("--limit", type=int, default=10, help="how many of the newest to show")
    hist_sub = hist.add_subparsers(dest="history_command")
    hist_search = hist_sub.add_parser("search", help="find finished tasks by words")
    hist_search.add_argument("words")
    hist_search.add_argument("--limit", dest="search_limit", type=int, default=5)
    hist_forget = hist_sub.add_parser("forget", help="delete history entries for good")
    hist_forget.add_argument("id", type=int, nargs="?", help="the entry number")
    hist_forget.add_argument("--all", action="store_true", help="delete every entry")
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
    if args.command == "resume":
        return _resume(settings, secret, args.task_id)
    if args.command == "tasks":
        return _tasks(settings)
    if args.command == "forget":
        return _forget(settings, args.task_ids, args.all)
    if args.command == "ui":
        return _ui(settings, secret, not args.no_browser)
    if args.command == "memory":
        return _memory(settings, secret, args)
    if args.command == "history":
        return _history(settings, secret, args)
    if args.command == "llm-check":
        return _llm_check(settings)
    if args.command == "audit":
        return _audit(settings, secret, args.limit)
    return 1  # unreachable: argparse enforces known commands


if __name__ == "__main__":
    sys.exit(main())
