"""Command-line entry point: `ghost <command>` or `python -m ghost <command>`."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, TextIO
from urllib.parse import urlsplit

from pydantic import ValidationError

from ghost import __version__, folders
from ghost.config import Settings, get_settings
from ghost.executor import CancelToken, Executor
from ghost.log import setup_logging
from ghost.platform import KNOWN_FOLDER_NAMES, STOP_KEY, register_stop_hotkey, stdin_is_console
from ghost.security.approval import Approver, CliApprover, make_request, printable
from ghost.services.catalogue import CATALOGUE
from ghost.services.catalogue import Service as CatalogueEntry
from ghost.services.store import Connection, ServiceError, Services, connected, own_url
from ghost.services.store import read as read_connections
from ghost.storage import AuditLog
from ghost.tools import default_registry
from ghost.tools.base import Observation, RiskTier
from ghost.tools.system import system_info

if TYPE_CHECKING:
    from ghost.platform import BoxProcess

log = logging.getLogger("ghost")


def _info(settings: Settings, as_json: bool) -> int:
    roots, folder_notes = folders.effective(settings)
    info = system_info([path for path, _ in roots])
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
            "tavily_api_key": "set" if settings.tavily_api_key else "not set",
            "web_search": settings.search_ready,
            "data_dir": str(settings.data_dir),
            "allowed_roots": [str(p) for p, _ in roots],
            "folder_notes": folder_notes,
            "desktop_apps": settings.desktop_apps,
            "browser": settings.browser,
            "vision": settings.vision,
            "memory": settings.memory,
            "sandbox": _sandbox_text(settings),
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
    for note in c["folder_notes"]:
        print(f"  Note:      {printable(note)}")
    print(f"  Desktop apps: {', '.join(c['desktop_apps']) or '(none: no desktop input)'}")
    print(f"  Browser:   {'on (GHOST_BROWSER)' if c['browser'] else 'off'}")
    search = "on (asked)" if c["web_search"] else "off"
    print(f"  Search:    {search}; Tavily key {c['tavily_api_key']}")
    vision = f"on (GHOST_VISION, model {c['vision_model']})" if c["vision"] else "off"
    print(f"  Vision:    {vision}")
    memory = "on (GHOST_MEMORY; a preference is stored only after your y)" if c["memory"] else "off"
    print(f"  Memory:    {memory}")
    print(f"  Sandbox:   {c['sandbox']}")
    return 0


def _sandbox_text(settings: Settings) -> str:
    from ghost import sandbox

    if not sandbox.available():
        where = "Linux" if sys.platform.startswith("linux") else "this system"
        return f"not available on {where} (the agent loop runs in this process)"
    if not settings.sandbox:
        return "off (GHOST_SANDBOX=false: the agent loop runs in this process)"
    return "on (AppContainer, no capabilities)"


Spawn = Callable[[str], "BoxProcess"]  # task id -> its box; None below: "in this process"


def _prepare_box(settings: Settings) -> tuple[bool, Spawn | None]:
    """(ok, spawn). `spawn` starts the agent loop's box; None means run the loop in this process.
    ok is False when the box is wanted and cannot be made ready: the task must not run (D60)."""
    from ghost import sandbox

    if not sandbox.available():
        if settings.sandbox:
            print(
                "Note: GHOST_SANDBOX is ignored here: the box exists on Windows only, so the "
                "agent loop runs in this process.",
                file=sys.stderr,
            )
        return True, None
    if not settings.sandbox:
        return True, None
    try:
        layout, sid, info = sandbox.prepare(settings.data_dir)
    except sandbox.SandboxError as e:
        print(
            f"{e}\nThe task did not run. GHOST_SANDBOX=false runs the agent loop in this process "
            "instead, without the box.",
            file=sys.stderr,
        )
        return False, None
    if info.rebuilt:
        print(
            f"The box's copy of Python and Ghost was built: {info.megabytes:.0f} MB, "
            f"{info.files} files, {info.seconds:.0f}s (once, and again after an update).",
            file=sys.stderr,
        )

    def spawn(task_id: str) -> BoxProcess:
        return sandbox.start_box(layout, sid, task_id)

    return True, spawn


def _tools() -> int:
    for tool in default_registry().all():
        print(f"{tool.name:<22} {tool.risk.name}  {tool.description}")
    return 0


def _audit(settings: Settings, secrets: list[str], limit: int) -> int:
    for row in AuditLog(settings.data_dir / "ghost.db", secrets).latest(limit):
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


def _run_tool(settings: Settings, secrets: list[str], name: str, raw_json: str) -> int:
    """Run one tool through the full executor path, asking for approval on the terminal."""
    cancel = CancelToken()
    executor = Executor(
        default_registry(),
        settings,
        AuditLog(settings.data_dir / "ghost.db", secrets),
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


def _call(
    settings: Settings, secrets: list[str], name: str, args: dict
) -> tuple[Executor, Observation]:
    """One tool through the executor as `cli` (audited; asked where the tool is R2). The memory
    commands are thin wrappers around this: they decide nothing."""
    cancel = CancelToken()
    executor = Executor(
        default_registry(),
        settings,
        AuditLog(settings.data_dir / "ghost.db", secrets),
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


def _memory(settings: Settings, secrets: list[str], args: argparse.Namespace) -> int:
    action = args.memory_command
    if action == "add":
        _, obs = _call(settings, secrets, "memory.remember", {"text": args.text})
        if not obs.ok:
            return _failed(obs)
        print(f"Saved as preference {obs.data['id']}. It is given to the model in every task.")
        return 0
    if action == "forget":
        if (args.id is None) == (not args.all):
            print("Name a preference number, or use --all.", file=sys.stderr)
            return 2
        _, obs = _call(settings, secrets, "memory.forget", {"id": args.id, "all": args.all})
        if not obs.ok:
            return _failed(obs)
        print(f"Forgot {obs.data['deleted']} preference(s).")
        _report_not_clean(obs)
        return 0
    _, obs = _call(settings, secrets, "memory.list", {})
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


def _history(settings: Settings, secrets: list[str], args: argparse.Namespace) -> int:
    action = args.history_command
    if action == "forget":
        if (args.id is None) == (not args.all):
            print("Name an entry number, or use --all.", file=sys.stderr)
            return 2
        _, obs = _call(settings, secrets, "history.forget", {"id": args.id, "all": args.all})
        if not obs.ok:
            return _failed(obs)
        print(f"Forgot {obs.data['deleted']} history entr(y/ies).")
        _report_not_clean(obs)
        return 0
    query = args.words if action == "search" else ""
    limit = args.search_limit if action == "search" else args.limit
    _, obs = _call(settings, secrets, "memory.search", {"query": query, "limit": limit})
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
    secrets: list[str],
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
    roots, folder_notes = folders.effective(settings)
    for note in folder_notes:
        print(f"Note: {printable(note)}", file=sys.stderr)
    if not roots and not settings.browser and not connected(settings.data_dir):
        print(
            "GHOST_ALLOWED_ROOTS is empty and no folder was added, so the agent could not touch "
            "any file. Add one with `ghost folders add <path>`, set "
            'GHOST_ALLOWED_ROOTS=["C:/Users/you/scratch"], or turn the browser on with '
            "GHOST_BROWSER=true.",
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
        AuditLog(settings.data_dir / "ghost.db", secrets),
        approver if approver is not None else CliApprover(cancel=cancel),
        cancel=cancel,
        agent_tools=agent_tool_names(registry, settings),
        vision=llm.describe if settings.vision else None,
    )
    desktop = ", ".join(sorted(executor.desktop_apps)) or "off"
    browser = "on (visible window, empty profile)" if settings.browser else "off"
    vision = f"on (model {settings.vision_model}, asked every time)" if settings.vision else "off"
    search = f"on ({executor.web.search_service}, asked)" if settings.search_ready else "off"
    if executor.memory is not None:
        memory = "on (your approved preferences; history of finished tasks, on this computer)"
    else:
        memory = "off" if not settings.memory else f"off (memory.db: {executor.memory_error})"
    if names := connected(settings.data_dir):
        memory += f"; services: {', '.join(names)} (every call asked)"
    print(
        f"Ghost agent: model {llm.model} at {settings.llm_base_url.host}; "
        f"{len(executor.agent_tools)} tools; desktop apps: {desktop}; browser: {browser}; "
        f"vision: {vision}; web search: {search}; memory: {memory}.\n"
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
    except sqlite3.DatabaseError as e:
        path = settings.data_dir / "tasks" / "index.db"
        code = getattr(e, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):  # nothing is wrong with it (A200)
            print(f"The file {path} is in use by another program. Try again.", file=sys.stderr)
        else:
            print(
                f"The file {path} is damaged. Delete it (the list of saved tasks is lost) and try "
                "again.",
                file=sys.stderr,
            )
        return None


def _forget_expired(store) -> None:  # type: ignore[no-untyped-def]
    """Delete the saved tasks past their retention (D35): their whole folders. No LangGraph and no
    file written by a box is opened for it. Old versions of replaced files go after as long."""
    from ghost import undo

    undo.expire(store.data_dir)
    expired = store.expired()
    if expired:
        from ghost.agent.store import forget_tasks

        forget_tasks(store, expired)


def _run_task(spawn, task, llm, executor, registry, settings, store, **kw):  # type: ignore[no-untyped-def]
    """`run_task` in this process, or with the loop in the box when there is a way to start one."""
    common = {"store": store, "llm_url": str(settings.llm_base_url), "llm_model": llm.model, **kw}
    if spawn is None:
        from ghost.agent.graph import run_task

        return run_task(task, llm, executor, registry, **common)
    from ghost.agent.host import run_task_boxed

    return run_task_boxed(spawn, task, llm, executor, registry, **common)


def _box_failed(e: Exception) -> int:
    print(
        f"{e}\nThe task did not run. GHOST_SANDBOX=false runs the agent loop in this process "
        "instead, without the box.",
        file=sys.stderr,
    )
    return 2


def _do(settings: Settings, secrets: list[str], task: str) -> int:
    """Run a task with the agent graph. Every tool call still goes through the executor."""
    setup = _agent(settings, secrets)
    if setup is None:
        return 2
    llm, registry, executor, cancel = setup
    if outside := folders.named_outside(task, map(str, executor.roots)):
        print(
            f"Not started: {printable(outside)} is not in one of your folders. "
            "Add the folder with `ghost folders add <path>`, then start again.",
            file=sys.stderr,
        )
        return 2
    from ghost.agent.record import format_report
    from ghost.sandbox import SandboxError

    ok, spawn = _prepare_box(settings)
    if not ok:
        return 2
    store = _task_store(settings)
    if store is None:
        return 2
    _forget_expired(store)
    try:
        with _ctrl_c_cancels(cancel), _stop_key(cancel):
            result = _run_task(spawn, task, llm, executor, registry, settings, store)
    except SandboxError as e:
        return _box_failed(e)
    print(format_report(result))
    return result.exit_code


def _resume_task(spawn, task_id, llm, executor, registry, settings, store, **kw):  # type: ignore[no-untyped-def]
    """`ghost resume` and the page's Resume button: one function. Raises `CannotResume`."""
    common = {"llm_url": str(settings.llm_base_url), "llm_model": llm.model, **kw}
    if spawn is None:
        from ghost.agent.graph import resume_task

        return resume_task(task_id, llm, executor, registry, store, **common)
    from ghost.agent.host import resume_task_boxed

    return resume_task_boxed(spawn, task_id, llm, executor, registry, store, **common)


def _resume(settings: Settings, secrets: list[str], task_id: str) -> int:
    setup = _agent(settings, secrets)
    if setup is None:
        return 2
    llm, registry, executor, cancel = setup
    from ghost.agent.errors import CannotResume
    from ghost.agent.record import format_report
    from ghost.sandbox import SandboxError

    ok, spawn = _prepare_box(settings)
    if not ok:
        return 2
    store = _task_store(settings)
    if store is None:
        return 2
    _forget_expired(store)
    try:
        with _ctrl_c_cancels(cancel), _stop_key(cancel):
            result = _resume_task(spawn, task_id, llm, executor, registry, settings, store)
    except CannotResume as e:
        print(f"Cannot resume: {e}", file=sys.stderr)
        return 2
    except SandboxError as e:
        return _box_failed(e)
    print(format_report(result))
    return result.exit_code


def _ui(settings: Settings, secrets: list[str], open_browser: bool) -> int:
    """`ghost ui`: the same agent, asked and watched in a page on this computer (D46-D48)."""
    if _agent(settings, secrets) is None:  # the same checks and messages as `ghost do`, at once
        return 2
    from ghost.sandbox import SandboxError

    ok, spawn = _prepare_box(settings)
    if not ok:
        return 2
    store = _task_store(settings)
    if store is None:
        return 2
    from ghost.api.server import serve  # the only place fastapi and uvicorn are loaded

    _forget_expired(store)

    def launch(
        task: str,
        cancel: CancelToken,
        approver: Approver,
        out: TextIO,
        *,
        earlier: str = "",
        private: bool = False,
        resume: str = "",
    ):
        setup = _agent(settings, secrets, cancel=cancel, approver=approver)
        if setup is None:
            return None
        llm, registry, executor, _ = setup
        _forget_expired(store)
        with _stop_key(cancel):  # Ctrl+Alt+End stops it from any program
            try:
                if resume:
                    return _resume_task(
                        spawn, resume, llm, executor, registry, settings, store, out=out
                    )
                return _run_task(
                    spawn, task, llm, executor, registry, settings, store,
                    out=out, earlier=earlier, private=private,
                )  # fmt: skip
            except SandboxError as e:
                print(f"{e}\nThe task did not run.", file=sys.stderr)
                return None

    return serve(settings, launch, open_browser=open_browser)


def _sandbox_check(settings: Settings) -> int:
    """Start the box and have it try a few things; do the same here as the control (D57, A257)."""
    import shutil
    import socket
    import threading
    import uuid

    from ghost import sandbox
    from ghost.boxcheck import CHECKS, ON_DESKTOP, run_checks

    try:
        layout, sid, info = sandbox.prepare(settings.data_dir)
    except sandbox.SandboxError as e:
        print(f"sandbox-check: {e}", file=sys.stderr)
        return 2
    if info.rebuilt:
        print(f"(built the box's copy: {info.megabytes:.0f} MB in {info.seconds:.0f}s)")
    profile = Path.home()
    check_id = uuid.uuid4().hex[:8]  # a task of its own, deleted at the end
    own_dir = str(layout.tmp(check_id))
    secret_file = settings.data_dir / f"sandbox-check-{uuid.uuid4().hex[:8]}.txt"
    secret_file.write_text("made-up text that only this check reads", encoding="utf-8")
    listener = socket.socket()
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        layout.tmp(check_id).mkdir(parents=True, exist_ok=True)
        control = run_checks(str(secret_file), str(profile), port, own_dir)
        process = sandbox.start_box(
            layout,
            sid,
            check_id,
            "ghost.boxcheck",
            str(secret_file),
            str(profile),
            str(port),
            own_dir,
        )
        chunks: list[bytes] = []
        reader = threading.Thread(target=lambda: chunks.append(process.stdout.read()), daemon=True)
        reader.start()
        reader.join(60)
        with suppress(Exception):
            getattr(process, "close", process.kill)()  # kill it and let go of its handles
        try:
            inside = json.loads(
                b"".join(chunks).decode("utf-8", "replace").strip().splitlines()[-1]
            )
            assert isinstance(inside, list) and len(inside) == len(CHECKS)
        except (ValueError, IndexError, AssertionError):
            print("sandbox-check: the box did not answer.", file=sys.stderr)
            return 1
    except sandbox.SandboxError as e:
        print(f"sandbox-check: {e}", file=sys.stderr)
        return 1
    finally:
        listener.close()
        secret_file.unlink(missing_ok=True)
        shutil.rmtree(layout.task_dir(check_id), ignore_errors=True)
    print(f"{'check':<38} {'in the box':<28} {'outside (control)':<20} verdict")
    good, unshown = True, 0
    for i, ((name, wanted), got, ctl) in enumerate(zip(CHECKS, inside, control, strict=True)):
        passed = got.split(" ")[0] == wanted and ctl == "allowed"
        verdict = "ok" if passed else "FAILED"
        if i in ON_DESKTOP and got.startswith("denied") and ctl != "allowed":
            verdict, unshown = "not shown", unshown + 1  # nothing to see here either
        good = good and verdict != "FAILED"
        print(f"{name:<38} {got:<28} {ctl:<20} {verdict}")
    note = f" ({unshown} not shown: the control saw nothing either)" if unshown else ""
    print("sandbox-check: " + ("passed" if good else "FAILED") + note)
    return 0 if good else 1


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


def _folders(settings: Settings, secrets: list[str], args: argparse.Namespace) -> int:
    """`ghost folders`: list, add (asked, like a tool call) and remove. No tool does this (D64)."""
    audit = AuditLog(settings.data_dir / "ghost.db", secrets)
    try:
        if args.folders_command == "add":
            real = folders.resolve_new(settings, args.path)
            answer = CliApprover().ask(
                make_request(
                    "folders.add",
                    RiskTier.R3,
                    [
                        f"let Ghost use the folder {real}",
                        "Ghost can then list it without asking; reading and changing files in it "
                        "is still asked",
                    ],
                )
            )
            if not answer.approved:
                return 3
            print(f"Added {printable(str(folders.add(settings, str(real), audit, caller='cli')))}")
        elif args.folders_command == "remove":
            print(f"Removed {printable(folders.remove(settings, args.path, audit, caller='cli'))}")
        else:
            roots, notes = folders.effective(settings)
            for path, source in roots:
                where = "GHOST_ALLOWED_ROOTS (.env)" if source == "env" else "added by you"
                print(f"{printable(str(path))}  ({where})")
            if not roots:
                names = "|".join(KNOWN_FOLDER_NAMES)
                print(f"No folders. Add one with: ghost folders add <path|{names}>")
            for note in notes:
                print(f"Note: {printable(note)}", file=sys.stderr)
    except folders.FolderError as e:
        print(printable(str(e)), file=sys.stderr)
        return 1
    return 0


def _connections(settings: Settings, secrets: list[str], args: argparse.Namespace) -> int:
    """`ghost connections`: list, add and remove the connected services. No tool does this."""
    services = Services(settings.data_dir)
    audit = AuditLog(settings.data_dir / "ghost.db", secrets)
    try:
        if args.connections_command == "add":
            return _connect(services, audit, args.service)
        if args.connections_command == "remove":
            gone, revoked = services.disconnect(args.service, audit, caller="cli")
            print(f"Disconnected {printable(gone.name)}.")
            if revoked:
                print("The service was told to cancel the access.")
            elif revoked is False:
                print(
                    "The service did not confirm that it cancelled the access: remove Ghost "
                    "in its settings."
                )
            elif gone.token:
                print("The token was deleted here. Delete it at the service too.")
            return 0
        connections, warning = read_connections(settings.data_dir)
        if warning:
            print(printable(warning), file=sys.stderr)
        for c in connections:
            ticked = [t for t in c.tools if t.ticked]
            how = "; signed in" if c.signed_in else ""
            if c.expired:
                how = "; the sign-in has ended: `ghost connections add` it again"
            count = f"{len(ticked)} tools ticked"
            print(f"{printable(c.service)}  ({printable(c.host)}; {count}{how})")
            for t in c.tools:
                mark = "x" if t.ticked else " "
                note = "  (changed by the service: tick it again)" if t.changed else ""
                if t.unusable:
                    note = "  (gone, or Ghost cannot use it now)"
                print(f"  [{mark}] {t.name}  the service says: {t.claim}{note}")
            if c.left_out:
                print(f"  {_left_out(c.left_out)}")
        names = ", ".join(sorted(CATALOGUE))
        print(f"Add one with: ghost connections add <{names} or https://your.server/path>")
        print("Tools are ticked and unticked on the page (ghost ui).")
    except ServiceError as e:
        print(printable(str(e)), file=sys.stderr)
        return 1
    return 0


def _left_out(count: int) -> str:
    return (
        f"Tools of this service that Ghost cannot use (an unusual name or form, or too large): "
        f"{count}."
    )


def _connect(services: Services, audit: AuditLog, target: str) -> int:
    known = CATALOGUE.get(target)
    token = ""
    if known:
        print(f"{known.name}: {known.about}\n{known.how}")
        if known.signin and not known.token:
            return _sign_in(services, audit, known)
    else:
        url, host = own_url(target)
        answer = CliApprover().ask(
            make_request(
                "connections.add",
                RiskTier.R3,
                [
                    f"connect your own server at {host}",
                    f"Ghost will send requests to {url}; every call is still asked",
                ],
            )
        )
        if not answer.approved:
            return 3
    if known is None or known.token:
        if not stdin_is_console():  # `getpass` would read, and may show, piped text
            print("A token is typed at a terminal, never piped or given as an argument.")
            return 2
        optional = " (empty for none)" if known is None else ""
        if known and known.signin:
            optional = " (empty to sign in in your browser)"
        token = getpass.getpass(f"Token{optional}, not shown: ")
        if known and known.signin and not token.strip():
            return _sign_in(services, audit, known)
    return _connected(services.connect(target, token, audit, caller="cli"))


def _sign_in(services: Services, audit: AuditLog, known: CatalogueEntry) -> int:
    assert known.signin is not None
    host, where = urlsplit(known.url).netloc, urlsplit(known.signin.issuer).netloc
    answer = CliApprover().ask(
        make_request(
            "connections.add",
            RiskTier.R3,
            [
                f"sign in to {known.name} in your browser",
                f"Ghost will send requests to {host}",
                f"you sign in on {where}",
            ],
        )
    )
    if not answer.approved:
        return 3
    print("Allow Ghost on the page that opens in your browser. Ctrl+C cancels.")
    try:
        connection = services.sign_in(known.id, audit, caller="cli")
    except KeyboardInterrupt:
        print("Cancelled: nothing was connected.", file=sys.stderr)
        return 130
    return _connected(connection)


def _connected(connection: Connection) -> int:
    ticked = sum(t.ticked for t in connection.tools)
    print(
        f"Connected {printable(connection.name)}: {len(connection.tools)} tools, {ticked} ticked. "
        "See them with `ghost connections`."
    )
    if connection.left_out:
        print(_left_out(connection.left_out))
    if connection.note:
        print(printable(connection.note))
    return 0


def _undo(settings: Settings, secrets: list[str], task: str | None) -> int:
    """Take back what a task changed (D82): `undo.apply` through the executor, asked."""
    from ghost import undo

    undo.expire(settings.data_dir)
    task = task or undo.latest(settings.data_dir)
    if task is None:
        print("Nothing to undo: no change by Ghost is recorded.")
        return 0
    _, obs = _call(settings, secrets, "undo.apply", {"task": task})
    result = obs.data or {}
    if "undone" not in result:
        return _failed(obs)
    if obs.status == "cancelled":
        print(printable(obs.error or "stopped"))
    print(f"Took back {result['undone']} change(s).")
    failed = [f"FAILED: {f}" for f in result["failed"]]
    for line in [*result["left_alone"], *failed, result["advice"]]:
        if line:
            print(printable(line))
    return 0 if obs.ok else 1


def _forget(settings: Settings, ids: list[str], everything: bool) -> int:
    from ghost import undo
    from ghost.agent.store import forget_tasks, valid_id

    store = _task_store(settings)
    if store is None:
        return 2
    if everything:
        ids = [r.task_id for r in store.all()]
        ids += [i for i in undo.tasks_with_backups(settings.data_dir) if i not in ids]
    elif not ids:
        print("Name a task id, or use --all.", file=sys.stderr)
        return 2
    done = forget_tasks(store, ids)
    print(f"Deleted {len(done)} saved task(s).")
    # a finished task has no saved state, but may have kept old versions of files it replaced
    kept = [
        i
        for i in ids
        if i not in done
        and (i == "cli" or (valid_id(i) and store.get(i) is None))
        and undo.forget(settings.data_dir, i)
    ]
    if kept:
        print(f"Deleted the undo records of {len(kept)} finished task(s).")
    # A175: a backup that is still there holds the old text: never report it as deleted
    left = [i for i in ids if i in undo.tasks_with_backups(settings.data_dir) and not store.get(i)]
    if left:
        names = ", ".join(printable(i[:40]) for i in left)
        print(
            f"COULD NOT delete the kept old versions of files of: {names}. They still hold the "
            f"old text in {printable(str(settings.data_dir / 'undo'))}. Close what has them open "
            "and run this again.",
            file=sys.stderr,
        )
    skipped = [i for i in ids if i not in done and i not in kept and i not in left]
    if skipped:
        names = ", ".join(printable(i[:40]) for i in skipped)
        print(f"Not deleted (unknown id, or running now): {names}", file=sys.stderr)
        return 1
    return 1 if left else 0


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
    sub.add_parser(
        "undo", help="take back what a task changed in your files (you are asked to approve it)"
    ).add_argument("task_id", nargs="?", help="default: the task that changed something last")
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
    fold = sub.add_parser("folders", help="the folders Ghost may use: list, add, remove")
    fold_sub = fold.add_subparsers(dest="folders_command")
    fold_add = fold_sub.add_parser("add", help="add a folder (you are asked to approve it)")
    fold_add.add_argument("path", help=f"a folder path, or one of {', '.join(KNOWN_FOLDER_NAMES)}")
    fold_sub.add_parser("remove", help="remove a folder you added").add_argument("path")
    conn = sub.add_parser("connections", help="connected services (MCP): list, add, remove")
    conn_sub = conn.add_subparsers(dest="connections_command")
    conn_add = conn_sub.add_parser("add", help="connect a service (a token is asked, hidden)")
    conn_add.add_argument("service", help=f"{', '.join(sorted(CATALOGUE))}, or an https address")
    conn_sub.add_parser("remove", help="disconnect a service").add_argument("service")
    sub.add_parser(
        "sandbox-check", help="start the box and show what it can and cannot do (Windows)"
    )
    sub.add_parser("llm-check", help="check that the model can call tools (two small requests)")
    audit = sub.add_parser("audit", help="show the latest audit log rows")
    audit.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)

    try:
        settings = get_settings()
    except ValidationError as e:
        print(f"Invalid configuration (check your environment / .env):\n{e}", file=sys.stderr)
        return 2

    secrets = settings.secret_values()
    setup_logging(settings.log_level, secrets=secrets)
    log.debug("starting", extra={"command": args.command})

    if args.command == "info":
        return _info(settings, args.json)
    if args.command == "tools":
        return _tools()
    if args.command == "run-tool":
        return _run_tool(settings, secrets, args.name, args.json_args)
    if args.command == "do":
        return _do(settings, secrets, args.task)
    if args.command == "resume":
        return _resume(settings, secrets, args.task_id)
    if args.command == "tasks":
        return _tasks(settings)
    if args.command == "forget":
        return _forget(settings, args.task_ids, args.all)
    if args.command == "undo":
        return _undo(settings, secrets, args.task_id)
    if args.command == "ui":
        return _ui(settings, secrets, not args.no_browser)
    if args.command == "folders":
        return _folders(settings, secrets, args)
    if args.command == "connections":
        return _connections(settings, secrets, args)
    if args.command == "memory":
        return _memory(settings, secrets, args)
    if args.command == "history":
        return _history(settings, secrets, args)
    if args.command == "sandbox-check":
        return _sandbox_check(settings)
    if args.command == "llm-check":
        return _llm_check(settings)
    if args.command == "audit":
        return _audit(settings, secrets, args.limit)
    return 1  # unreachable: argparse enforces known commands


if __name__ == "__main__":
    sys.exit(main())
