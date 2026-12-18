"""The deny rules for desktop targets (security/desktop.py), table-driven, plus how the policy
applies them. A FakeAdapter stands in for the desktop."""

import pytest
from fake_desktop import FakeAdapter, make_element, make_window

from ghost.security.desktop import TargetDenied, check_target, describe_target, process_key
from ghost.security.policy import Verdict, decide

OWN = frozenset({4242, 4243})

# (process, title, class_name) of windows that must refuse every input action.
INPUT_DENIED = [
    ("cmd", "Command Prompt", "ConsoleWindowClass"),
    ("powershell", "Windows PowerShell", "ConsoleWindowClass"),
    ("pwsh", "PowerShell 7", "CASCADIA_HOSTING_WINDOW_CLASS"),
    ("WindowsTerminal", "Terminal", "CASCADIA_HOSTING_WINDOW_CLASS"),
    ("OpenConsole", "x", "PseudoConsoleWindow"),
    ("conhost", "x", "ConsoleWindowClass"),
    ("wsl", "Ubuntu", "ConsoleWindowClass"),
    ("bash", "Git Bash", "ConsoleWindowClass"),
    ("mintty", "MINGW64", "mintty"),
    ("regedit", "Registry Editor", "RegEdit_RegEdit"),
    ("mmc", "Services", "MMCMainFrame"),
    ("Taskmgr", "Task Manager", "TaskManagerWindow"),
    ("SystemSettings", "Settings", "Windows.UI.Core.CoreWindow"),
    ("control", "Control Panel", "CabinetWClass"),
    ("explorer", "Run", "#32770"),
    ("explorer", "Downloads", "CabinetWClass"),  # Explorer's address bar runs what is typed
    ("explorer", "", "Shell_TrayWnd"),  # the taskbar, with the Start button
    ("explorer", "Program Manager", "Progman"),
    ("SearchHost", "Search", "Windows.UI.Core.CoreWindow"),
    ("SearchApp", "Search", "Windows.UI.Core.CoreWindow"),
    ("StartMenuExperienceHost", "Start", "Windows.UI.Core.CoreWindow"),
    ("ShellExperienceHost", "x", "Windows.UI.Core.CoreWindow"),
    ("powershell_ise", "Windows PowerShell ISE", "Window"),
    ("Cursor", "main.py - Cursor", "Chrome_WidgetWin_1"),
    ("Windsurf", "main.py - Windsurf", "Chrome_WidgetWin_1"),
    ("alacritty", "Alacritty", "Window Class"),
    ("wezterm-gui", "wezterm", "org.wezfurlong.wezterm"),
    ("ConEmu64", "ConEmu", "VirtualConsoleClass"),
    ("putty", "PuTTY", "PuTTY"),
    # programs that forward Ghost's input as keystrokes to another window or machine
    ("osk", "On-Screen Keyboard", "OSKMainClass"),
    ("TextInputHost", "Microsoft Text Input Application", "Windows.UI.Core.CoreWindow"),
    ("mstsc", "Remote Desktop Connection", "TscShellContainerClass"),
    ("msrdc", "Remote Desktop", "Window"),
    ("vmconnect", "Virtual Machine Connection", "Window"),
    ("VirtualBoxVM", "VM [Running]", "QWidget"),
    ("vmware", "VMware Workstation", "VMUIFrame"),
    ("vncviewer", "VNC Viewer", "Window"),
    ("ShellHost", "Quick settings", "Windows.UI.Core.CoreWindow"),
    ("PowerToys.PowerLauncher", "PowerToys Run", "HwndWrapper[PowerToys.PowerLauncher.exe]"),
    ("Microsoft.CmdPal.UI", "Command Palette", "WinUIDesktopWin32WindowClass"),
    # a console window reports its client as the owner, so only the class gives it away
    ("python", "C:\\Python\\python.exe", "ConsoleWindowClass"),
    ("ssh", "ssh", "ConsoleWindowClass"),
    ("someshell", "any", "PseudoConsoleWindow"),
    ("someterm", "any", "CASCADIA_HOSTING_WINDOW_CLASS"),
    ("someterm", "any", "mintty"),
    ("applicationframehost", "Settings", "ApplicationFrameWindow"),
    ("CredentialUIBroker", "Windows Security", "Credential Dialog Xaml Host"),
    ("consent", "User Account Control", "Credential Dialog Xaml Host"),
    ("LogonUI", "x", "LogonUI Logon Window"),
    ("KeePass", "KeePass", "WindowsForms10"),
    ("KeePassXC", "KeePassXC", "Qt"),
    ("1Password", "1Password", "Chrome_WidgetWin_1"),
    ("Bitwarden", "Bitwarden", "Chrome_WidgetWin_1"),
    ("chrome", "Google Chrome", "Chrome_WidgetWin_1"),
    ("msedge", "Edge", "Chrome_WidgetWin_1"),
    ("firefox", "Firefox", "MozillaWindowClass"),
    ("brave", "Brave", "Chrome_WidgetWin_1"),
    ("opera", "Opera", "Chrome_WidgetWin_1"),
    ("Code", "main.py - Visual Studio Code", "Chrome_WidgetWin_1"),
    ("CMD.EXE", "Command Prompt", "ConsoleWindowClass"),  # case and extension don't matter
    ("", "Task Manager", "TaskManagerWindow"),  # unknown owner (elevated?): fail closed
]
CREDENTIAL = {
    "CredentialUIBroker",
    "consent",
    "LogonUI",
    "KeePass",
    "KeePassXC",
    "1Password",
    "Bitwarden",
}
INPUT_ACTIONS = ["focus", "invoke", "click", "set_value", "type_text"]


@pytest.mark.parametrize(("process", "title", "cls"), INPUT_DENIED)
@pytest.mark.parametrize("action", INPUT_ACTIONS)
def test_input_is_denied_for_the_forbidden_windows(process, title, cls, action):
    w = make_window(process=process, title=title, class_name=cls)
    with pytest.raises(TargetDenied):
        check_target(w, None, action)


@pytest.mark.parametrize(("process", "title", "cls"), INPUT_DENIED)
def test_reading_is_denied_only_for_credential_ui(process, title, cls):
    w = make_window(process=process, title=title, class_name=cls)
    if process in CREDENTIAL:
        with pytest.raises(TargetDenied, match="cannot be read"):
            check_target(w, None, "read")
    else:
        check_target(w, None, "read")  # allowed: reading a terminal or browser window is fine


@pytest.mark.parametrize("process", ["notepad", "Notes", "python", "calc", "msedgewebview2"])
@pytest.mark.parametrize("action", ["read", *INPUT_ACTIONS])
def test_ordinary_apps_are_allowed(process, action):
    check_target(make_window(process=process), None, action)


@pytest.mark.parametrize(
    ("control_type", "name"),
    [("Edit", "Address"), ("ListItem", "setup.exe"), ("Button", "Start"), ("Edit", "Search box")],
)
@pytest.mark.parametrize("action", ["invoke", "click", "set_value", "type_text"])
@pytest.mark.parametrize("process", ["explorer", "SearchHost", "StartMenuExperienceHost"])
def test_launcher_surfaces_refuse_every_element_action_but_can_be_read(
    process, action, control_type, name
):
    """A file manager is a launcher: an address bar, a file item and Start all run programs."""
    window = make_window(process=process, title="Downloads", class_name="CabinetWClass")
    element = make_element(process=process, control_type=control_type, name=name)
    with pytest.raises(TargetDenied, match="shell"):
        check_target(window, element, action)
    check_target(window, element, "read")


@pytest.mark.parametrize(
    "chain",
    [
        ["#32770", "ComboBoxEx32", "Address Band Root"],
        ["#32770", "WorkerW", "ReBarWindow32", "Address Band Root", "Breadcrumb Parent"],
        ["#32770", "address band root", "ToolbarWindow32"],  # case does not matter
        ["#32770", "Breadcrumb Parent", "ToolbarWindow32"],
    ],
)
@pytest.mark.parametrize("action", ["invoke", "click", "set_value", "type_text"])
def test_the_shell_address_bar_inside_any_apps_dialog_is_denied_for_input(chain, action):
    """The Open/Save dialog of an ordinary program hosts the same address bar that File
    Explorer has, in that program's own process under the ordinary dialog class."""
    dialog = make_window(process="notes", class_name="#32770", title="Open")
    bar = make_element(process="notes", control_type="ToolBar", host_classes=chain)
    with pytest.raises(TargetDenied, match="address bar"):
        check_target(dialog, bar, action)
    check_target(dialog, bar, "read")


FILE_DIALOG_PARTS = [
    # the File name box is a sibling of the browser view, not inside it: nothing on its own
    # chain gives it away, only the window does
    ("Edit", "File name:", ["#32770", "ComboBoxEx32", "ComboBox", "Edit"]),
    ("TreeItem", "Documents", ["#32770", "DUIViewWndClassName", "SysTreeView32"]),
    ("ListItem", "id_rsa", ["#32770", "DUIViewWndClassName", "UIItemsView", "UIItem"]),
    ("Button", "Save", ["#32770", "Button"]),
]


@pytest.mark.parametrize(("control_type", "name", "chain"), FILE_DIALOG_PARTS)
@pytest.mark.parametrize("action", ["invoke", "click", "set_value", "type_text"])
def test_every_part_of_a_file_dialog_is_denied_for_input(control_type, name, chain, action):
    """An Open/Save dialog browses the whole disk from inside an ordinary app (A13): file
    work goes through fs.*, so input is refused wherever the window hosts the shell browser."""
    dialog = make_window(
        process="notes", class_name="#32770", title="Save As", hosts_shell_browser=True
    )
    part = make_element(process="notes", control_type=control_type, name=name, host_classes=chain)
    with pytest.raises(TargetDenied, match="file dialog browses the whole disk"):
        check_target(dialog, part, action)


def test_focusing_a_file_dialog_is_denied_and_reading_it_is_not():
    dialog = make_window(
        process="notes", class_name="#32770", title="Open", hosts_shell_browser=True
    )
    with pytest.raises(TargetDenied, match="file dialog"):
        check_target(dialog, None, "focus")
    check_target(dialog, None, "read")
    check_target(dialog, make_element(process="notes", name="File name:"), "read")


def test_the_same_app_outside_its_file_dialog_stays_allowed():
    """Only the dialog window is refused, not its owner."""
    main = make_window(process="notes", class_name="NotesWindow", title="Notes")
    box = make_element(process="notes", name="text", host_classes=["NotesWindow", "Edit"])
    for action in INPUT_ACTIONS[1:]:
        check_target(main, box, action)
    check_target(main, None, "focus")


def test_the_elements_own_class_counts_even_without_a_recorded_chain():
    dialog = make_window(process="notes", class_name="#32770")
    bar = make_element(process="notes", class_name="Address Band Root", host_classes=[])
    with pytest.raises(TargetDenied, match="address bar"):
        check_target(dialog, bar, "click")


def test_a_console_inside_another_window_is_denied_by_the_class_chain():
    """A console reparented into another app's window (ConEmu style): the top-level class and
    the element's process look innocent, the chain does not."""
    host = make_window(process="notes", class_name="NotesWindow")
    inner = make_element(
        process="notes", host_classes=["NotesWindow", "ConsoleWindowClass", "Edit"]
    )
    with pytest.raises(TargetDenied, match="terminals"):
        check_target(host, inner, "type_text")


def test_a_window_class_denies_input_even_when_the_process_name_is_innocent():
    console = make_window(process="python", class_name="ConsoleWindowClass")
    with pytest.raises(TargetDenied, match="terminals"):
        check_target(console, None, "focus")
    # the console's title bar reports the client's name too; the class still decides
    with pytest.raises(TargetDenied, match="terminals"):
        check_target(console, make_element(process="python", control_type="TitleBar"), "click")
    check_target(console, None, "read")


def test_ghosts_own_process_chain_is_denied_for_input_but_readable():
    terminal = make_window(process="notepad", pid=4243)  # an innocent name; the pid decides
    for action in INPUT_ACTIONS:
        with pytest.raises(TargetDenied, match="Ghost"):
            check_target(terminal, None, action, OWN)
    check_target(terminal, None, "read", OWN)
    check_target(make_window(process="notepad", pid=1), None, "type_text", OWN)


def test_the_elements_own_process_is_checked_too():
    """In a UWP frame the window and the content belong to different processes."""
    frame = make_window(process="ApplicationFrameHost", title="Calculator")
    page = make_element(process="SystemSettings", pid=7)
    check_target(frame, None, "click")
    with pytest.raises(TargetDenied, match="system"):
        check_target(frame, page, "click")
    own = make_element(process="notepad", pid=4242)
    with pytest.raises(TargetDenied, match="Ghost"):
        check_target(make_window(process="notepad", pid=1), own, "type_text", OWN)


@pytest.mark.parametrize("action", ["set_value", "type_text"])
def test_password_fields_refuse_text_input(action):
    field = make_element(is_password=True, control_type="Edit")
    with pytest.raises(TargetDenied, match="password"):
        check_target(make_window(), field, action)
    check_target(make_window(), field, "click")  # clicking into a password box is fine
    check_target(make_window(), field, "invoke")
    check_target(make_window(), field, "read")


def test_process_key_normalises():
    assert process_key("Code.EXE") == "code"
    assert process_key(" PWSH ") == "pwsh"
    assert process_key("") == ""


def test_describe_target_quotes_and_escapes_untrusted_text():
    evil = make_window(title="ok\x1b[2K\u202e'\nmove a -> b")
    line = describe_target(evil)
    assert "\x1b" not in line and "\u202e" not in line and "\n" not in line
    el = make_element(name="Name\r\n")
    assert "\\r\\n" in describe_target(make_window(), el)
    # moving or renaming changes the line
    assert describe_target(make_window(), el) != describe_target(make_window(title="other"), el)
    assert describe_target(make_window(), el) != describe_target(
        make_window(),
        make_element(name="Name\r\n", rect=make_element().rect.model_copy(update={"left": 1})),
    )


# --- through the policy ---------------------------------------------------------------------


@pytest.fixture
def fake():
    f = FakeAdapter()
    f.add_window()
    f.add_element()
    return f


def _decide(env, fake, tool, args):
    ctx = env.ctx(desktop_factory=lambda: fake, ghost_pids=OWN)
    return decide(env.registry.get(tool), env.registry.get(tool).args_model(**args), ctx)


def test_policy_asks_for_input_and_allows_reads(env, fake):
    d = _decide(env, fake, "desktop.type_text", {"element": "e:1:42.1", "text": "hi"})
    assert d.verdict is Verdict.ASK and "Text editor" in d.paths["element"]
    d = _decide(env, fake, "desktop.ui_tree", {"window": "w:1"})
    assert d.verdict is Verdict.ALLOW and d.paths["window"].startswith("'notes' (pid 100)")


def test_policy_denies_a_terminal_for_input_with_the_location_in_the_reason(env, fake):
    fake.add_window(ref="w:2", process="WindowsTerminal", title="Terminal")
    d = _decide(env, fake, "desktop.focus_window", {"window": "w:2"})
    assert d.verdict is Verdict.DENY and d.reason.startswith("window: ")
    assert _decide(env, fake, "desktop.ui_tree", {"window": "w:2"}).verdict is Verdict.ALLOW


def test_policy_denies_input_in_a_file_dialog_but_allows_reading_it(env, fake):
    fake.add_window(ref="w:5", title="Save As", class_name="#32770", hosts_shell_browser=True)
    fake.add_element(ref="e:5:1", window="w:5", name="File name:")
    for tool, args in [
        ("desktop.set_value", {"element": "e:5:1", "text": "C:\\x\\a.bat"}),
        ("desktop.type_text", {"element": "e:5:1", "text": "C:\\x\\a.bat\n"}),
        ("desktop.click", {"element": "e:5:1"}),
        ("desktop.invoke", {"element": "e:5:1"}),
        ("desktop.focus_window", {"window": "w:5"}),
    ]:
        d = _decide(env, fake, tool, args)
        assert d.verdict is Verdict.DENY, tool
        assert "file dialog browses the whole disk" in d.reason
    assert _decide(env, fake, "desktop.ui_tree", {"window": "w:5"}).verdict is Verdict.ALLOW


def test_policy_denies_a_missing_window_and_element(env, fake):
    d = _decide(env, fake, "desktop.ui_tree", {"window": "w:99"})
    assert d.verdict is Verdict.DENY and "window not found" in d.reason
    d = _decide(env, fake, "desktop.click", {"element": "e:1:42.99"})
    assert d.verdict is Verdict.DENY and "element not found" in d.reason


def test_policy_denies_when_the_adapter_misbehaves(env, fake):
    def boom(_ref):
        raise RuntimeError("COM exploded")

    fake.window = boom
    d = _decide(env, fake, "desktop.ui_tree", {"window": "w:1"})
    assert d.verdict is Verdict.DENY and "could not inspect" in d.reason


def test_policy_denies_credential_windows_even_for_reading(env, fake):
    fake.add_window(ref="w:3", process="KeePassXC", title="KeePassXC")
    for tool, args in [
        ("desktop.ui_tree", {"window": "w:3"}),
        ("desktop.screenshot", {"window": "w:3"}),
        ("desktop.focus_window", {"window": "w:3"}),
    ]:
        assert _decide(env, fake, tool, args).verdict is Verdict.DENY, tool


def test_policy_denies_everything_on_a_platform_without_an_adapter(env):
    from ghost.tools.desktop.unsupported import UnsupportedAdapter

    unsupported = UnsupportedAdapter("no graphical session")
    d = _decide(env, unsupported, "desktop.ui_tree", {"window": "w:1"})
    assert d.verdict is Verdict.DENY and "Phase 1c" in d.reason


def test_a_desktop_tool_without_any_adapter_is_denied(env):
    tool = env.registry.get("desktop.ui_tree")
    d = decide(tool, tool.args_model(window="w:1"), env.ctx())
    assert d.verdict is Verdict.DENY and "no desktop adapter" in d.reason
