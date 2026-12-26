"""The box launcher: what the agent loop runs from, who it runs as and how it is started (D57-D60).

The box is a Windows AppContainer **with no network capability**: no network at all (not even
127.0.0.1), no access to anything of the owner's, and only two folders of Ghost's own that it may
touch:

    data/box/runtime/        a read-only copy of Python, the packages and Ghost's source (this
                             module builds it, and builds it again when `uv.lock`, the Python
                             version or Ghost's source changes), granted to the box's SID
    data/tasks/<task id>/    read and write, for this one task: its saved state and its temporary
                             folder (D59, amended). The grant names a capability SID that is made
                             from the task id and given only to the box of that task, so the box of
                             one task cannot open the folder of another. `data/tasks/` itself is
                             the host's.

Everything that acts stays outside, in the process the owner started. The Win32 calls are in
`ghost/platform.py`; this module decides what to copy, what to grant and what to start. On Linux it
reports "not available" (D60): the agent loop runs in the process, as before.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import sysconfig
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

from ghost import platform as ghost_platform
from ghost.agent.store import valid_id

if TYPE_CHECKING:
    from ghost.platform import BoxProcess

PROFILE = "Ghost.AgentBox"  # one fixed profile: its SID never changes, so the grants stay valid
# The reader of documents (9e, D80) has a profile of its own: two boxes of one profile share its
# folder and named objects, and a hostile document's reader has no business near the agent's box.
READER_PROFILE = "Ghost.Reader"
READER_MODULE = "ghost.reader"
FORMAT = 2  # raise it when the way the copy is made changes: every copy is then built again
BOX_MODULE = "ghost.box"
_META = "meta.json"

# Packages of the project's environment that the box never imports (Pillow, the browser, the
# desktop, web search and the UI server belong to the host). They are not copied: less to
# read, less to build. `tests/sandbox/test_gonogo.py` shows that what the box needs is still there.
_NOT_COPIED = frozenset(
    {
        "playwright",
        "ruff",
        "pytest",
        "_pytest",
        "pluggy",
        "iniconfig",
        "PIL",
        "pillow",
        "mss",
        "uiautomation",
        "comtypes",
        "fastapi",
        "starlette",
        "uvicorn",
        "__pycache__",
    }
)
_PYTHON_NOT_COPIED = frozenset(
    {
        "site-packages",
        "test",
        "tests",
        "idlelib",
        "tkinter",
        "turtledemo",
        "ensurepip",
        "include",
        "libs",
        "Scripts",
        "tcl",
        "Doc",
        "lib2to3",
    }
)

_BOOT = '''\
"""The only way the box starts: it names the runtime copy's folders and nothing else."""
import runpy
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / "src"), str(root / "site")]
module = sys.argv[1]
sys.argv = [module, *sys.argv[2:]]
runpy.run_module(module, run_name="__main__", alter_sys=True)
'''


class SandboxError(Exception):
    """The box cannot be made ready or started. The message says why."""


def available() -> bool:
    """The box exists on Windows only (D60)."""
    return sys.platform == "win32"


@dataclass(frozen=True)
class BoxLayout:
    """Where the box's two folders are. Both are made by Ghost, under its own data folder."""

    data_dir: Path

    @property
    def runtime(self) -> Path:
        return self.data_dir / "box" / "runtime"

    @property
    def tasks(self) -> Path:
        return self.data_dir / "tasks"

    def task_dir(self, task_id: str) -> Path:
        return self.tasks / task_id

    def tmp(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "tmp"

    @property
    def python(self) -> Path:
        return self.runtime / "python" / "python.exe"

    @property
    def boot(self) -> Path:
        return self.runtime / "boot.py"


@dataclass(frozen=True)
class RuntimeInfo:
    rebuilt: bool
    seconds: float
    megabytes: float
    files: int


def _project_root() -> Path:
    import ghost

    return Path(ghost.__file__).resolve().parents[2]


def _ghost_source() -> Path:
    import ghost

    return Path(ghost.__file__).resolve().parent


def fingerprint() -> str:
    """What the copy was made from: the copy format, the Python version, the locked packages
    (`uv.lock`, or the installed packages' names and versions when there is no lock file) and every
    `.py` file of Ghost. A change in any of them builds the copy again."""
    digest = hashlib.sha256()
    digest.update(f"{FORMAT}\0{sys.version}\0".encode())
    lock = _project_root() / "uv.lock"
    if lock.is_file():
        digest.update(lock.read_bytes())
    else:
        installed = sorted(f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions())
        digest.update("\n".join(installed).encode())
    source = _ghost_source()
    for path in sorted(source.rglob("*.py")):
        digest.update(path.relative_to(source).as_posix().encode() + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _skip(names: frozenset[str]) -> Callable[[str, list[str]], set[str]]:
    def ignore(_directory: str, entries: list[str]) -> set[str]:
        return {e for e in entries if e in names or e.endswith(".pth")}

    return ignore


def _drop_read_only(func, path, _exc):  # type: ignore[no-untyped-def]
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: Path) -> None:
    """Delete a folder, including files a copy made read-only. Raises `OSError` if one is in use."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_drop_read_only)
    else:  # pragma: no cover - 3.11 spells the argument differently
        shutil.rmtree(path, onerror=_drop_read_only)


def _count(folder: Path) -> tuple[int, int]:
    files = size = 0
    for entry in folder.rglob("*"):
        if entry.is_file():
            files += 1
            size += entry.stat().st_size
    return files, size


def current_fingerprint(layout: BoxLayout) -> str | None:
    """What the existing copy was made from, or None if there is no usable copy."""
    try:
        meta = json.loads((layout.runtime / _META).read_text(encoding="utf-8"))
        ok = layout.python.is_file() and layout.boot.is_file()
        return meta["fingerprint"] if ok and isinstance(meta["fingerprint"], str) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


_RENAME_WAITS = (0.1, 0.2, 0.4, 0.8, 1.5)  # seconds: 3 in all


def _rename(fresh: Path, to: Path) -> None:
    """Windows refuses to rename a folder while something (a virus scanner) holds a file just
    written in it, which is over in a moment. Only that error is tried again."""
    for wait in _RENAME_WAITS:
        try:
            fresh.rename(to)
            return
        except PermissionError:
            time.sleep(wait)
    fresh.rename(to)


def build_runtime(
    layout: BoxLayout, sid: str, *, force: bool = False, also: tuple[str, ...] = ()
) -> RuntimeInfo:
    """Make `data/box/runtime/` if it is missing or out of date, and let only the box SID (and the
    SIDs in `also`) read it.

    The folder is made empty, the grant is put on it, and then the files are copied in: every file
    inherits the grant as it is created, so nothing walks 8,000 files afterwards. The copy is made
    next to the old one and takes its place at the end."""
    started = time.perf_counter()
    wanted = fingerprint()
    if not force and current_fingerprint(layout) == wanted:  # counting 10,000 files is for a build
        return RuntimeInfo(False, time.perf_counter() - started, 0.0, 0)
    box_dir = layout.runtime.parent
    box_dir.mkdir(parents=True, exist_ok=True)
    fresh = box_dir / f"runtime.new-{secrets.token_hex(3)}"
    fresh.mkdir()
    try:
        for reads in (sid, *also):
            ghost_platform.grant_appcontainer(fresh, reads, write=False)
        shutil.copytree(
            sys.base_prefix, fresh / "python", ignore=_skip(_PYTHON_NOT_COPIED), symlinks=False
        )
        shutil.copytree(sysconfig.get_paths()["purelib"], fresh / "site", ignore=_skip(_NOT_COPIED))
        shutil.copytree(
            _ghost_source(),
            fresh / "src" / "ghost",
            ignore=shutil.ignore_patterns("__pycache__", "static"),
        )
        (fresh / "boot.py").write_text(_BOOT, encoding="utf-8")
        # The box may not write .pyc files (read-only, and -B), so they are made here, once, by
        # the copy's own Python (fixed arguments, no shell; every core, about 12 s for 10,000
        # files). A file that does not compile only loses its .pyc: the box compiles it in memory.
        subprocess.run(
            [str(fresh / "python" / "python.exe"), "-I", "-m", "compileall", "-q", "-j", "0"]
            + [str(fresh)],
            capture_output=True,
            timeout=600,
            check=False,
        )
        (fresh / _META).write_text(json.dumps({"fingerprint": wanted}), encoding="utf-8")
        if layout.runtime.exists():
            remove_tree(layout.runtime)
        _rename(fresh, layout.runtime)
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    files, size = _count(layout.runtime)
    return RuntimeInfo(True, time.perf_counter() - started, size / 1e6, files)


def capability_name(task_id: str) -> str:
    """The name the task's capability SID is made from. The SID is a fixed function of the name."""
    return f"ghost-task-{task_id}"


def _checked_id(task_id: str) -> str:
    if not valid_id(task_id):
        raise SandboxError(f"not a task id: {task_id[:40]!r}")
    return task_id


def make_task_dir(layout: BoxLayout, task_id: str) -> str:
    """The one folder this task's box may write: its folder (with a `tmp` inside), granted read and
    write to the task's capability SID and to nobody else. Returns that SID as text. The grant also
    reaches files already in the folder (a saved state): a file copied in by the host has none."""
    _checked_id(task_id)
    layout.tmp(task_id).mkdir(parents=True, exist_ok=True)
    cap = ghost_platform.derive_capability_sid(capability_name(task_id))
    ghost_platform.grant_appcontainer(layout.task_dir(task_id), cap, write=True)
    return cap


def box_environment(layout: BoxLayout, task_id: str) -> dict[str, str]:
    """The box's environment, built from nothing: no `GROQ_*`, no `GHOST_*`, no `PATH`, nothing of
    the owner's. Python needs the system folder; the temporary folder is the box's own. Windows
    refuses to start an AppContainer process whose environment has no `LOCALAPPDATA` (error 203,
    measured; any value does), so it names the box's own folder."""
    system_root = os.environ.get("SYSTEMROOT") or "C:\\Windows"
    tmp = str(layout.tmp(task_id))
    return {"SYSTEMROOT": system_root, "TEMP": tmp, "TMP": tmp, "LOCALAPPDATA": tmp}


def unshare_tasks_folder(layout: BoxLayout, sid: str) -> None:
    """Only the per-task folders carry a grant. Round 1's build gave the profile SID a Modify entry
    on `data/tasks/` itself, which every new task folder would inherit: every box could then
    reach every task (A165). Whatever entry for the profile SID is there is taken away (and the
    copies inherited by what is inside); a folder that does not exist yet has none."""
    folder = layout.tasks
    if folder.is_dir():
        ghost_platform.revoke_appcontainer(folder, sid)


def prepare(data_dir: Path) -> tuple[BoxLayout, str, RuntimeInfo]:
    """Everything the boxes need before any task: the profiles and the runtime copy (built if it is
    missing or out of date). A task's folder is made when its box starts (`start_box`). Raises
    `SandboxError` with the reason."""
    if not available():
        raise SandboxError("the box is not available on this system (Windows only for now)")
    layout = BoxLayout(data_dir)
    try:
        sid = ghost_platform.appcontainer_create(PROFILE)
        unshare_tasks_folder(layout, sid)
        reader_sid = ghost_platform.appcontainer_create(READER_PROFILE)
        info = build_runtime(layout, sid, also=(reader_sid,))
    except (OSError, subprocess.SubprocessError) as e:
        raise SandboxError(f"the box could not be made ready: {e}") from e
    return layout, sid, info


def start_box(
    layout: BoxLayout, sid: str, task_id: str, module: str = BOX_MODULE, *args: str
) -> BoxProcess:
    """Start `python -I -S -B -m <module>` from the runtime copy in the box of one task: the box
    gets that task's capability and so reaches that task's folder only. The caller owns the
    returned process: `close()` (or the end of this process) kills it."""
    if not available():
        raise SandboxError("the box is not available on this system (Windows only for now)")
    try:
        cap = make_task_dir(layout, task_id)
        return ghost_platform.start_in_appcontainer(
            layout.python,
            ["-I", "-S", "-B", "-X", "utf8", str(layout.boot), module, *args],
            layout.runtime,
            box_environment(layout, task_id),
            sid,
            [cap],
        )
    except OSError as e:
        raise SandboxError(f"the box could not be started: {e}") from e


def start_reader(
    layout: BoxLayout, kind: str, environment: dict[str, str], memory_limit: int
) -> BoxProcess:
    """Start `ghost.reader` for one document: the reader's own profile, no capability (so no
    folder to write and no network), its memory limited. The caller owns the process."""
    if not available():
        raise SandboxError("the box is not available on this system (Windows only for now)")
    try:
        sid = ghost_platform.appcontainer_create(READER_PROFILE)
        return ghost_platform.start_in_appcontainer(
            layout.python,
            ["-I", "-S", "-B", "-X", "utf8", str(layout.boot), READER_MODULE, kind],
            layout.runtime,
            environment,
            sid,
            memory_limit=memory_limit,
        )
    except OSError as e:
        raise SandboxError(f"the box could not be started: {e}") from e
