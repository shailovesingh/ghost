"""Path scope: decide whether a path string may be touched, *after* resolving it.

The order matters and is the whole point of this module:

1. Reject suspicious raw strings (ADS, device names, UNC, 8.3 aliases, ...) before any
   filesystem call, because these are exactly the tricks that make a naive prefix check lie.
2. Resolve symlinks and junctions with `os.path.realpath`.
3. Only then compare the *resolved* path with the allowed roots, component by component.

Callers must act on the returned resolved `Path`, never on the raw string.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path

import ghost
from ghost.platform import known_folder

__all__ = [
    "PathDenied",
    "PathNotFound",
    "autorun_places",
    "check_raw",
    "confirm_final",
    "credential_dirs",
    "is_link_like",
    "listed_entries",
    "many_paths",
    "project_dir",
    "resolve_in_roots",
]


class PathDenied(Exception):
    """The path is outside the allowed scope or uses a forbidden form. `reason` is safe to show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PathNotFound(PathDenied):
    """In scope, but nothing is there. An ordinary error, not a security denial."""


# Windows reserved device names (the stem before the first dot, any case). The superscript
# digits are reserved too.
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)$", re.I)
_SHORT_NAME = re.compile(r"~\d")  # possibly an 8.3 alias such as PROGRA~1
_DRIVE = re.compile(r"^[A-Za-z]:")
_SEPARATORS = re.compile(r"[\\/]")

# Characters that can disguise a path in a prompt or log: controls (ESC, CR, LF, C1), format
# characters (bidi overrides, zero-width), line/paragraph separators and surrogates.
_BAD_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}

# Directory names that are credential stores wherever they appear.
_DENIED_DIR_NAMES = {".ssh", ".aws", ".gnupg"}
# File names that are secrets wherever they appear (lower-case fnmatch patterns).
_DENIED_FILE_PATTERNS = (".env", "id_rsa*", "id_ed25519*", "*.pem", "*.key", "*.kdbx")
# File names Windows reads or runs by itself: never written, moved or moved onto.
_AUTORUN_NAMES = {"desktop.ini", "autorun.inf"}
# What Windows cannot hold in a new name (`:` and control characters are refused for every path).
_UNCREATABLE = frozenset('<>"|?*')
MAX_NAME = 255  # one component, in UTF-16 units (Windows' count)


def is_link_like(st: os.stat_result) -> bool:
    """True for symlinks and for Windows reparse points (junctions, mount points).

    Uses `st_file_attributes` when present, so the core needs no OS branch. Deliberately
    conservative: any reparse point counts, including cloud placeholders.
    """
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


@lru_cache
def project_dir() -> Path:
    """The Ghost source tree (first parent with pyproject.toml). Always off limits."""
    here = Path(ghost.__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return here  # installed package: protect at least the package directory


def credential_dirs() -> list[Path]:
    """Fixed list of credential and browser-profile locations. Always off limits."""
    home = Path.home()
    dirs = [
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".config" / "gh",
        home / ".config" / "google-chrome",
        home / ".config" / "chromium",
        home / ".config" / "microsoft-edge",
        home / ".mozilla",
    ]
    windows = [
        ("APPDATA", ("Microsoft", "Credentials")),
        ("LOCALAPPDATA", ("Microsoft", "Credentials")),
        ("APPDATA", ("Microsoft", "Protect")),
        ("LOCALAPPDATA", ("Google", "Chrome", "User Data")),
        ("LOCALAPPDATA", ("Microsoft", "Edge", "User Data")),
        ("APPDATA", ("Mozilla", "Firefox")),
    ]
    for var, rel in windows:
        base = os.environ.get(var)
        if base:
            dirs.append(Path(base, *rel))
    return dirs


def autorun_places() -> list[Path]:
    """Folders whose content runs by itself (PowerShell profiles, Startup): no tool may write
    there or move anything into or out of them. Reading stays as it is. Documents is looked up
    where Windows says it is (OneDrive can move it)."""
    documents = [Path.home() / "Documents"]
    with suppress(NotImplementedError):  # Linux until Phase 1c
        documents.append(known_folder("documents"))
    places = [d / name for d in documents for name in ("WindowsPowerShell", "PowerShell")]
    for var in ("APPDATA", "PROGRAMDATA"):
        if base := os.environ.get(var):
            places.append(Path(base, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"))
    return places


def _check_characters(text: str) -> None:
    if any(unicodedata.category(c) in _BAD_CATEGORIES for c in text):
        raise PathDenied("control or invisible character in path")


def _check_component(comp: str) -> None:
    """The rules for one name, whatever it is used for."""
    if comp in (".", ".."):
        raise PathDenied("'.' and '..' components are not allowed; use absolute paths")
    if comp.endswith((".", " ")):
        raise PathDenied(f"component {comp!r} ends with a dot or space (Windows alias)")
    if _RESERVED.match(comp.split(".")[0].rstrip(" ")):
        raise PathDenied(f"component {comp!r} is a reserved device name")
    if _SHORT_NAME.search(comp):
        raise PathDenied(f"component {comp!r} may be an 8.3 short name")


def _check_new_names(path: str) -> None:
    """For a path something is to be made at: every part of it that does not exist yet must be a
    name that can be created (A261). Parts that exist are not judged (on Linux a folder may hold
    `?`); new ones are held to the Windows rule on every system, like the reserved names."""
    probe = Path(path)
    while probe != probe.parent and not os.path.lexists(probe):
        name = probe.name
        if _UNCREATABLE.intersection(name):
            raise PathDenied(f'a new name may not hold < > " | ? * : {name!r}')
        if len(name.encode("utf-16-le", errors="replace")) // 2 > MAX_NAME:
            raise PathDenied(f"a new name is longer than {MAX_NAME} characters")
        probe = probe.parent


def check_raw(raw: str) -> str:
    """Validate the unresolved string; return it with `~` expanded."""
    if not raw or not raw.strip():
        raise PathDenied("empty path")
    _check_characters(raw)
    p = os.path.expanduser(raw) if raw.startswith("~") else raw
    if p[:2] in ("\\\\", "//", "\\/", "/\\"):
        raise PathDenied("UNC, device and extended-length (\\\\?\\) paths are not allowed")
    drive = _DRIVE.match(p)
    if ":" in (p[2:] if drive else p):
        raise PathDenied("':' is only allowed in a drive letter (alternate data streams)")
    for comp in _SEPARATORS.split(p[2:] if drive else p):
        if comp:
            _check_component(comp)
    if not Path(p).is_absolute():
        raise PathDenied("path must be absolute")
    return p


def _key(p: str | Path) -> Path:
    """Comparison form: normcase (case-insensitive on Windows) as a Path, for is_relative_to."""
    return Path(os.path.normcase(str(p)))


# Where the roots and the protected places really are, kept for one batch of checks (`many_paths`).
_PLACES: ContextVar[dict[str, Path] | None] = ContextVar("ghost_places", default=None)


@contextmanager
def many_paths() -> Iterator[None]:
    """For one batch of checks (a rule's paths, a search's hits): the roots and the protected places
    are resolved once, not once per path (about 20 lookups each, most of a check's time). The path
    being checked is always resolved anew, and outside this block nothing is kept."""
    token = _PLACES.set({})
    try:
        yield
    finally:
        _PLACES.reset(token)


def _place(p: Path) -> Path:
    """The comparison form of where a root or a protected location really is."""
    kept = _PLACES.get()
    if kept is None:
        return _key(os.path.realpath(p))
    if (found := kept.get(str(p))) is None:
        found = kept[str(p)] = _key(os.path.realpath(p))
    return found


def confirm_final(actual: str, expected: Path) -> None:
    """R5: the path the OS reports for the handle that was actually opened (`actual`) must be the
    resolved path that was checked and approved (`expected`). Raises `PathDenied` otherwise, so the
    caller reads or moves nothing. Compared the way the scope check compares (case-folded)."""
    if _key(actual) != _key(expected):
        raise PathDenied("the item opened is not the one that was checked: the path was changed")


def resolve_in_roots(
    raw: str,
    roots: Sequence[Path],
    *,
    must_exist: bool = False,
    denied: Iterable[Path] = (),
    move_source: bool = False,
    write: bool = False,
) -> Path:
    """Return the resolved path, or raise `PathDenied`.

    `denied` holds extra always-off-limits directories (e.g. the data dir). `move_source=True`
    applies the extra rules for a path that will be *relocated*: it may not be an allowed root,
    and it may not contain a protected location (moving an ancestor would carry that location
    out of its protected path). `write=True` (implied by `move_source`) also refuses the places
    and file names that run by themselves. Existence is checked last, so a path outside the roots
    never reveals whether it exists.
    """
    expanded = check_raw(raw)
    resolved = Path(os.path.realpath(expanded))
    key = _key(resolved)

    root_keys = [_place(r) for r in roots]
    if not any(key.is_relative_to(r) for r in root_keys):
        raise PathDenied(
            "outside the allowed roots" if root_keys else "no allowed roots are configured"
        )
    if move_source and key in root_keys:
        raise PathDenied("an allowed root itself cannot be moved")

    for protected in (project_dir(), *credential_dirs(), *denied):
        protected_key = _place(protected)
        if key.is_relative_to(protected_key):
            raise PathDenied(f"protected location ({protected.name or protected})")
        # Checked in both directions: moving an ancestor would relocate the protected
        # location to a path that no longer matches this list.
        if move_source and protected_key.is_relative_to(key):
            raise PathDenied(f"contains a protected location ({protected.name or protected})")
    if any(part in _DENIED_DIR_NAMES for part in key.parts):
        raise PathDenied("credential directory")
    name = key.name.lower()
    if any(fnmatch(name, pattern) for pattern in _DENIED_FILE_PATTERNS):
        raise PathDenied("credential or secret file")
    # A261, after the scope checks: a path outside them must not show whether it exists
    if write and not move_source:
        _check_new_names(str(resolved))
    if write or move_source:
        if name in _AUTORUN_NAMES:
            raise PathDenied("a file that Windows reads or runs by itself")
        for place in autorun_places():
            place_key = _place(place)
            if key.is_relative_to(place_key):
                raise PathDenied(f"a place programs start from by themselves ({place.name})")
            # moving (or making) a folder above it would carry content into or out of it
            if place_key.is_relative_to(key):
                raise PathDenied(f"contains a place programs start from ({place.name})")

    if must_exist and not os.path.lexists(resolved):
        raise PathNotFound("path does not exist")
    return resolved


def listed_entries(
    folder: str, roots: Sequence[Path], denied: Iterable[Path] = ()
) -> Callable[[str], bool]:
    """For a search (A266): which entries of one listed folder a read check would accept, judged by
    name alone. `entry(name)` answers as `resolve_in_roots(folder/name)` would for an entry that
    is not a link, at the cost of one set lookup and a few patterns instead of about 20 ms. The
    folder is resolved and checked here, once. If it is not where it says it is (swapped since it
    was listed), or holds anything unusual, every name gets the full check."""

    def full(name: str) -> bool:
        try:
            resolve_in_roots(os.path.join(folder, name), roots, denied=denied)
        except PathDenied:
            return False
        return True

    key = _key(folder)
    protected = [_place(p) for p in (project_dir(), *credential_dirs(), *denied)]
    try:
        check_raw(folder)
    except PathDenied:
        return full
    if (
        _key(os.path.realpath(folder)) != key
        or not any(key.is_relative_to(_place(r)) for r in roots)
        or any(key.is_relative_to(p) for p in protected)
        or any(part in _DENIED_DIR_NAMES for part in key.parts)
    ):
        return full
    inside = {p.name for p in protected if p.parent == key}  # a protected place listed here

    def entry(name: str) -> bool:
        lower = os.path.normcase(name)
        if ":" in name:  # (Linux)
            return False
        try:
            _check_characters(name)
            for comp in _SEPARATORS.split(name):  # (Linux: `check_raw` splits at `\\` too)
                if comp:
                    _check_component(comp)
        except PathDenied:
            return False
        lowered = lower.lower()
        return not (
            lower in inside
            or lower in _DENIED_DIR_NAMES
            or any(fnmatch(lowered, pattern) for pattern in _DENIED_FILE_PATTERNS)
        )

    return entry
