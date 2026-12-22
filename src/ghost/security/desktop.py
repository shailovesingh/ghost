"""Deterministic deny rules for desktop targets (windows and UI elements).

The policy calls `resolve_target` for every `WindowRef`/`ElementRef` argument, the same way it
resolves an `FsPath`. The rules are fixed lists in code with no configuration, because a
setting that loosens them is one setting away from typing into a terminal (decision D17).

Why input into a terminal, shell, system tool or real browser is refused: typing there would
be a shell tool (or a change to the real browser profile, or to system settings) by the back
door, and none of it passes the filesystem scope check.

The rules follow the *capability*, not one program's name: anything that runs what is typed
into it (a console, File Explorer's address bar, Start/Search) is refused, whatever it is called.
Window classes are checked as well as executable names, because names can be changed. A list of
names can never be complete, so the approval prompt and the audit log remain the backstop.
"""

from __future__ import annotations

from collections.abc import Callable

from ghost.tools.base import DesktopAction, TargetArg, ToolError
from ghost.tools.desktop import DesktopAdapter, ElementInfo, WindowInfo


class TargetDenied(Exception):
    """A desktop target is refused by policy. `reason` is safe to show to the caller."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# Process names, lower case and without ".exe".
_TERMINALS = frozenset(
    {"cmd", "powershell", "powershell_ise", "pwsh", "windowsterminal", "openconsole", "conhost"}
    | {"wsl", "bash", "mintty", "alacritty", "wezterm", "wezterm-gui", "conemu", "conemu64"}
    | {"putty"}
)
# Window classes of consoles and terminal emulators. Unlike an executable name, a class is not
# chosen by whoever launched the program, and a classic console window reports its *client* (any
# program, e.g. python or ssh) as its owner process, so the name rule alone misses it.
_TERMINAL_CLASSES = frozenset(
    {"consolewindowclass", "pseudoconsolewindow", "cascadia_hosting_window_class", "mintty"}
)
# The shell's address bar: File Explorer's, and the same component inside every program's common
# Open/Save dialog (hosted in *that* program's process, under the ordinary `#32770` dialog class).
# It runs what is typed, so a rule keyed on the process or on the top-level window misses it:
# the policy looks for these classes anywhere on an element's chain of ancestors instead.
_ADDRESS_BAND_CLASSES = frozenset({"address band root", "breadcrumb parent"})
# Programs that turn Ghost's input into keystrokes for *another* window (on-screen keyboards do
# not take focus, so a click on a key types into whatever is in front, which defeats the focus
# check), forward it to another machine whose UI Ghost can't see (remote desktop, VMs), or are
# keystroke-driven launchers.
_KEYSTROKE_FORWARDERS = frozenset(
    {"osk", "textinputhost", "mstsc", "msrdc", "vmconnect", "virtualboxvm", "vmware"}
    | {"vncviewer", "shellhost", "powertoys.powerlauncher", "microsoft.cmdpal.ui"}
)
# The Windows shell and its launchers. File Explorer's address bar runs what is typed, an
# Invoke on a file item runs it, and Start/Search launch what is typed on Enter: each is a
# "shell tool" by the back door, so the whole processes are off limits for input.
_SHELL_SURFACES = frozenset(
    {"explorer", "searchhost", "searchapp", "startmenuexperiencehost", "shellexperiencehost"}
)
_SYSTEM_TOOLS = frozenset({"regedit", "mmc", "taskmgr", "systemsettings", "control"})
_CREDENTIAL_UI = frozenset(
    {"credentialuibroker", "consent", "logonui", "keepass", "keepassxc", "1password", "bitwarden"}
)
_REAL_BROWSERS = frozenset({"chrome", "msedge", "firefox", "brave", "opera"})
# D17: editors with a built-in terminal (VS Code and its forks)
_EDITORS_WITH_TERMINAL = frozenset({"code", "cursor", "windsurf"})

_TEXT_ACTIONS: frozenset[DesktopAction] = frozenset({"set_value", "type_text"})


def process_key(name: str) -> str:
    """Normalise a process name for comparison: lower case, without `.exe`."""
    name = name.strip().lower()
    return name[:-4] if name.endswith(".exe") else name


# Generic hosts: one process that shows the windows of many programs (or runs scripts). Listing one
# would allow all of them, so they can never be listed in GHOST_DESKTOP_APPS.
_GENERIC_HOSTS = frozenset(
    {"applicationframehost", "dllhost", "svchost", "rundll32", "wscript", "cscript", "mshta"}
)


def is_generic_host(process: str) -> bool:
    """Does one process of this (normalised) name show the windows of many programs? Then a
    process id says nothing about which program a window belongs to (Phase 5 masking)."""
    return process in _GENERIC_HOSTS


_FORBIDDEN_NAME_CHARS = frozenset('\\/:*?"<>|')


def _name_denial(process: str) -> str | None:
    """Why input into any window of this *process name* is refused, or None. Shared by the
    input rule and by the check on GHOST_DESKTOP_APPS, so the two cannot drift apart."""
    if process in _CREDENTIAL_UI:
        return "credential UI and password managers are off limits"
    if process in _TERMINALS:
        return "terminals and shells are off limits for input"
    if process in _SHELL_SURFACES:
        return "the Windows shell (Explorer, Start, Search) launches programs; off limits for input"
    if process in _KEYSTROKE_FORWARDERS:
        return "it forwards input to other windows or machines (keyboard, remote, launcher)"
    if process in _SYSTEM_TOOLS:
        return "system and admin tools are off limits for input"
    if process in _REAL_BROWSERS:
        return "the user's real browser is off limits (the browser uses its own profile)"
    if process in _EDITORS_WITH_TERMINAL:
        return "editors with a built-in terminal are off limits for input"
    return None


def listable_app(name: str) -> str:
    """Normalise one GHOST_DESKTOP_APPS entry, or raise `ValueError` with the reason.

    An app on the fixed deny list can never be listed (the deny list wins over the allow-list,
    so a listing would only be a trap), and neither can a generic host that shows other
    programs' windows."""
    key = process_key(name)
    if not key or any(c in _FORBIDDEN_NAME_CHARS or ord(c) < 32 for c in key):
        raise ValueError(f"{name!r} is not a process name (use e.g. notepad, without a path)")
    if reason := _name_denial(key):
        raise ValueError(f"{name!r} is on Ghost's deny list and cannot be listed: {reason}")
    if key in _GENERIC_HOSTS:
        raise ValueError(f"{name!r} hosts the windows of many programs and cannot be listed")
    return key


def _input_denial(w: WindowInfo, process: str, own_pids: frozenset[int]) -> str | None:
    """Why input into a window of `process` is refused, or None."""
    if not process:
        return "the owning process is unknown (it may be elevated)"
    if w.pid in own_pids:
        return "it belongs to Ghost or the terminal that runs Ghost"
    if reason := _name_denial(process):
        return reason
    if w.class_name.lower() in _TERMINAL_CLASSES:
        return "terminals and shells are off limits for input"
    if process == "applicationframehost" and w.title.strip().lower() == "settings":
        return "system settings are off limits for input"
    return None


def read_denial(process: str, *, agent: bool, apps: frozenset[str]) -> str | None:
    """Why the content of a window or element of `process` may not be read, or None.

    Credential UI is hidden from everyone. The agent additionally sees only the apps the owner
    listed in GHOST_DESKTOP_APPS: what it reads is sent to the LLM provider. An unknown owner (an
    elevated process) is not listed, so it is refused for the agent too.
    """
    if process in _CREDENTIAL_UI:
        return "credential UI and password managers cannot be read"
    if agent and process not in apps:
        # The name is left out: what is running is data too, and this text goes to the provider.
        return "that application is not in GHOST_DESKTOP_APPS, so the agent cannot read it"
    if agent and _name_denial(process):
        # Settings refuse to list such an app; if one gets here anyway, the deny list still wins.
        return "that application is on Ghost's deny list, so the agent cannot read it"
    return None


def check_target(
    window: WindowInfo,
    element: ElementInfo | None,
    action: DesktopAction,
    own_pids: frozenset[int],
    *,
    agent: bool,
    apps: frozenset[str],
) -> None:
    """Raise `TargetDenied` unless `action` on this window (and element) is allowed.

    Both processes are checked: in a UWP frame the window belongs to one process and the
    content to another. `own_pids` is Ghost's process and its ancestors (the terminal).

    Reading: credential UI is hidden from everyone; the agent reads only `apps`, and not a file
    dialog (it lists the whole disk). Input, for every caller: the fixed deny list first, then
    only `apps` (the allow-list, empty by default).
    """
    owners = [(window, process_key(window.process_name))]
    if element is not None:
        owners.append(
            (window.model_copy(update={"pid": element.pid}), process_key(element.process_name))
        )
    if action == "read":
        for _, process in owners:
            if reason := read_denial(process, agent=agent, apps=apps):
                raise TargetDenied(reason)
        if agent and window.hosts_shell_browser:
            raise TargetDenied("a file dialog lists the whole disk; the agent cannot read it")
        if agent and window.class_name.lower() in _TERMINAL_CLASSES:
            raise TargetDenied("the agent cannot read a terminal")
        return
    for owner, process in owners:
        if reason := _input_denial(owner, process, own_pids):
            raise TargetDenied(reason)
    if window.hosts_shell_browser:
        # An Open/Save/folder dialog is the shell's file browser inside an ordinary app: its
        # File name box, folder tree and list reach every path, around GHOST_ALLOWED_ROOTS.
        raise TargetDenied("a file dialog browses the whole disk; file work goes through fs.*")
    if element is not None:
        chain = {c.lower() for c in [*element.host_classes, element.class_name]}
        if chain & _ADDRESS_BAND_CLASSES:
            raise TargetDenied("the shell's address bar runs what is typed; off limits for input")
        if chain & _TERMINAL_CLASSES:
            raise TargetDenied("terminals and shells are off limits for input")
    if element is not None and element.is_password and action in _TEXT_ACTIONS:
        raise TargetDenied("password fields cannot be set or typed into")
    # Last, so a deny-listed program is always reported as such. Both owners must be listed.
    for _, process in owners:
        if process not in apps:
            who = "the application" if agent else repr(process)  # (see read_denial)
            raise TargetDenied(
                f"input is allowed only in apps listed in GHOST_DESKTOP_APPS; {who} is not"
            )


def describe_target(window: WindowInfo, element: ElementInfo | None = None) -> str:
    """The one-line identity of a target, as shown in the approval prompt and bound by its hash.

    `!r` quotes and escapes the untrusted strings. The re-check before acting compares this
    whole line, so a window that moved or was renamed since approval is refused.
    """
    where = f"{window.process_name or '?'!r} (pid {window.pid}) window {window.title!r}"
    if element is None:
        return f"{where} [{window.ref}]"
    r = element.rect
    return (
        f"{where} > {element.control_type} {element.name!r} id={element.automation_id!r}"
        f" rect=({r.left},{r.top},{r.right},{r.bottom})"
        f" owner={element.process_name or '?'!r} (pid {element.pid}) [{element.ref}]"
    )


def lookup_target(
    adapter: DesktopAdapter, kind: str, ref: str
) -> tuple[WindowInfo, ElementInfo | None]:
    """Find the current window (and element) behind a reference. Raises `ToolError` if gone."""
    if kind == "window":
        return adapter.window(ref), None
    element = adapter.element(ref)
    return adapter.window(element.window_ref), element


def resolve_target(
    get_adapter: Callable[[], DesktopAdapter],
    marker: TargetArg,
    ref: str,
    own_pids: frozenset[int],
    *,
    agent: bool,
    apps: frozenset[str],
) -> str:
    """Look the reference up, apply the deny rules and return the target's identity line.

    Fails closed: anything that goes wrong while inspecting the target is a denial.
    """
    try:
        window, element = lookup_target(get_adapter(), marker.kind, ref)
    except ToolError as e:
        raise TargetDenied(str(e)) from None
    except Exception as e:
        raise TargetDenied(f"could not inspect the {marker.kind}: {type(e).__name__}") from e
    check_target(window, element, marker.action, own_pids, agent=agent, apps=apps)
    return describe_target(window, element)
