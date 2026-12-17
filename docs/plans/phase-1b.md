# Phase 1b plan: Windows desktop

**Status:** approved by the owner 2026-12-17, including D15–D19
**Baseline:** branch `phase-1a` at `433103c` (Phase 1a approved; 235 tests pass, 1 skipped; ruff clean)
**New dependencies:** `uiautomation` and `mss`, both Windows-only (§9)

## 1. Goal

Ghost can see and operate the Windows desktop through the same executor as the file tools:

- list windows and monitors;
- read a window's UI Automation tree;
- take screenshots that are kept on this machine;
- focus a window;
- invoke, click, set a value or type, on **elements**, never raw coordinates.

**Acceptance (from the roadmap):**

- A screenshot's size equals the monitor's physical resolution (1920×1080 at 125%).
- In Notepad, the edit box is found through UI Automation, typed into and read back.
- This is shown by an automated opt-in test against a Ghost-owned window, and by an owner run on Notepad.

**Out of scope:**

- key combinations and hotkeys (Ctrl+S, Win+R), drag, scrolling, right-click;
- clicking at raw coordinates;
- Linux (Phase 1c);
- sending screenshots anywhere (Phase 5);
- the LLM (Phase 3).

## 2. Carry-overs from Phase 1a (do first)

1. **A11:** `ToolRegistry.register` raises unless `issubclass(tool.args_model, ToolArgs)`. Add one test.
2. **Approvals from a real console only.** `CliApprover` uses `isatty()`, which is true for Windows `NUL`.
   - Add `ghost.platform.stdin_is_console()`. On Windows it uses `GetConsoleMode(GetStdHandle(STD_INPUT_HANDLE))`; elsewhere it uses `isatty()`.
   - This keeps the OS check behind the platform seam.
   - `CliApprover` uses it, so `NUL`, pipes and files are denied before any prompt.
3. **Every argument that changes behaviour must appear in the approval text.** Add a registry test from the review's Later list:
   - For every R2+ tool, change each argument in turn (paths, `parents`, element refs, text) and assert that the `describe()` output changes.
   - This becomes necessary now that tools take arguments other than paths.

## 3. Modules

| File | Contents |
|---|---|
| `src/ghost/tools/desktop/__init__.py` | The `DesktopAdapter` protocol, the target and element models, and `get_adapter()` (chosen once from `PlatformInfo.desktop_adapter`) |
| `src/ghost/tools/desktop/windows.py` | `WindowsAdapter`: the only module that imports `uiautomation` and `mss` |
| `src/ghost/tools/desktop/unsupported.py` | An adapter whose every method raises `ToolError("desktop tools need Phase 1c on this platform: <note>")` |
| `src/ghost/tools/desktop/tools.py` | The `desktop.*` tools and `register()`. Platform-neutral: these call only the adapter |
| `src/ghost/security/desktop.py` | `check_target(target, action) -> None or raise TargetDenied`: the deterministic deny rules in §6 |
| `src/ghost/platform.py` | `ensure_dpi_awareness()` (made public), `stdin_is_console()` |
| `src/ghost/tools/base.py`, `security/policy.py` | New `WindowRef` and `ElementRef` markers, resolved by the policy the same way `FsPath` is |
| `tests/helpers/target_window.py` | A Ghost-owned test window (ctypes, stdlib): a Win32 `EDIT` box and a `BUTTON` that changes the window title when pressed |

## 4. Adapter interface (`tools/desktop/__init__.py`)

```python
class DesktopAdapter(Protocol):
    def monitors(self) -> list[Monitor]                      # reuse ghost.platform.Monitor
    def windows(self) -> list[WindowInfo]
    def window(self, ref: str) -> WindowInfo                 # raises if gone
    def ui_tree(self, ref: str, max_depth: int, max_nodes: int) -> list[ElementInfo]
    def element(self, ref: str) -> ElementInfo               # re-find by ref; raises if gone
    def element_at(self, x: int, y: int) -> ElementInfo | None
    def screenshot(self, monitor: int | None, window: str | None, dest: Path) -> ShotInfo
    def focus(self, window_ref: str) -> None
    def foreground(self) -> WindowInfo | None
    def invoke(self, ref: str) -> None
    def click(self, ref: str) -> None
    def set_value(self, ref: str, text: str) -> None
    def type_text(self, ref: str, text: str, ctx: ToolContext) -> None
    def read_value(self, ref: str) -> str | None
```

- **`WindowInfo`:** `ref`, `title`, `class_name`, `pid`, `process_name`, `rect`, `monitor`, `is_foreground`.
- **`ElementInfo`:**
  - `ref`, `window_ref`, `control_type`, `name`, `automation_id`, `class_name`, `rect`, `monitor`;
  - `enabled`, `focusable`, `is_password`;
  - `patterns` (a set of `invoke`, `value`, `toggle`, `text`);
  - `value` (`None` for password fields; capped at 200 characters).
- **Coordinates:** every `rect` is in physical pixels in virtual-desktop coordinates, plus a monitor index (the CLAUDE.md rule).
- **References are strings that survive a process restart,** because each `ghost run-tool` is a new process.
  - A window ref is `w:<hwnd>`.
  - An element ref is `e:<hwnd>:<runtime-id joined with .>`.
  - `element(ref)` finds the element again by walking that window's tree (bounded) and matching the UIA runtime id.
- **Untrusted text.** Titles, names and values are content that could be used to inject instructions. They are capped in length, and printed only through `printable()` in prompts. Phase 3 will wrap them as untrusted data.

## 5. Tools (`tools/desktop/tools.py`)

| Tool | Tier | Arguments | Behaviour | Verify |
|---|---|---|---|---|
| `desktop.screen_info` | R0 | — | Monitors (physical, scale, primary), DPI awareness confirmed, foreground window | — |
| `desktop.list_windows` | R1 | `limit≤200` | Visible top-level windows; windows denied for reading (§6) are listed only as `{ref, process_name, "hidden": true}` | — |
| `desktop.ui_tree` | R1 | `window` (`WindowRef`), `max_depth` 1–8 (default 4), `max_nodes≤500` | Flat list of `ElementInfo` with depth; `truncated` flag; honours cancel and the deadline | — |
| `desktop.screenshot` | R1 | `monitor` (index) **or** `window` (`WindowRef`) | PNG via `mss.MSS()` + `mss.tools.to_png` to `data_dir/screenshots/<utc-ts>.png`. Returns path, size, monitor. Keeps the newest 50 files and deletes older ones (Ghost's own data, not user files) | — |
| `desktop.focus_window` | R2 | `window` | Brings the window to the foreground | `foreground().ref == window` |
| `desktop.invoke` | R2 | `element` (`ElementRef`) | UIA InvokePattern. If the element doesn't support it, error: `use desktop.click` | `None` (see D18) |
| `desktop.click` | R2 | `element` | Left-click at the element's centre. **Occlusion check:** `element_at(centre)` must be the target or its descendant, otherwise it refuses | `None` (see D18) |
| `desktop.set_value` | R2 | `element`, `text` (1–2000 characters) | UIA ValuePattern.SetValue; needs no focus | `read_value == text` |
| `desktop.type_text` | R2 | `element`, `text` (1–2000 characters) | Focus the element, check focus, then type **literal** text in chunks of 32 characters, re-checking focus and cancel before each chunk. The library's key syntax (`{Ctrl}`, `{Win}` and so on) is escaped, so `{Win}r` types those six characters | `read_value` ends with `text` |

### Approval text (`describe`)

Approval lines name the window (process name and title), the element (control type, name, automation id and rect), and for text tools the **full text**, escaped. The approval hash covers exactly these lines (D14 binding, as in 1a).

### Re-check before acting

Just before acting, the tool re-resolves the ref. It refuses with `element changed since it was approved` (audited as `denied`, exit 3) if any of these differ from the approved values:

- `pid`, `process_name`, `control_type`, `name`, `automation_id`.

This is the UI version of the 1a re-check for paths that change between approval and action.

## 6. Security rules (`security/desktop.py`, called by the policy)

The policy resolves every `WindowRef`/`ElementRef` through the adapter, as it does `FsPath`, and calls `check_target`. The rules are fixed lists in code, with no configuration to loosen them:

| Rule | Read (list detail, tree, window screenshot) | Input (focus, invoke, click, set, type) |
|---|---|---|
| **Terminals and shells:** `cmd`, `powershell`, `pwsh`, `WindowsTerminal`, `OpenConsole`, `conhost`, `wsl`, `bash`, `mintty` | allow | **deny** (typing into a shell would be a shell tool by the back door) |
| **Ghost's own console window**, and every window of Ghost's parent process chain | allow | **deny** |
| **System and admin tools:** `regedit`, `mmc`, `taskmgr`, `SystemSettings`, `control`, the Run dialog (`#32770` titled "Run" in `explorer`) | allow | **deny** (system settings are R3/R4) |
| **Credential UI and password managers:** `CredentialUIBroker`, `consent`, `LogonUI`, `KeePass`, `KeePassXC`, `1Password`, `Bitwarden` | **deny** | **deny** |
| **The user's real browsers:** `chrome`, `msedge`, `firefox`, `brave`, `opera` | allow | **deny** (Phase 2 uses a dedicated profile; typing into the real browser would bypass that rule) |
| **Code editors with a built-in terminal:** `Code` | allow | **deny** (owner decision D17) |
| **Any element with `is_password`** | value redacted | **deny** set and type |

Process names are compared case-insensitively, without `.exe`. A window that has disappeared is denied with `window not found`.

## 7. DPI awareness and COM

- **DPI.** `WindowsAdapter.__init__` calls `ghost.platform.ensure_dpi_awareness()` **before** importing `uiautomation`, which sets DPI awareness itself on import. It then asserts that awareness is per-monitor. The trial run (below) showed the taskbar at `(0,1020)-(1920,1080)`, which is physical pixels.
- **COM.** UI Automation runs on the thread that calls the tool (the executor runs tools on the calling thread). No UIA objects cross threads.

## 8. Tests

### Unit tests (all platforms, default run)

- **Policy target rules.** Table-driven over the §6 rules with a `FakeAdapter`:
  - each denied process for input, and the read rules;
  - password redaction and the deny on input;
  - Ghost's own console (an injected pid chain).
- **Executor with `FakeAdapter`:**
  - approval lines include the full escaped text and the element identity;
  - an element changed between approval and action gives `denied`;
  - an occluded click is refused;
  - a `type_text` focus loss mid-way stops, reports the chunks typed and gives verified=False;
  - cancel works.
- **Key-syntax escaping** (a pure function): `{Win}r`, `{{`, `+^%~` all type literally.
- **Registry:** element- and window-like field names must use `ElementRef`/`WindowRef`; A11; the every-argument-in-the-approval test from §2.3.
- **Factory:** Linux, WSL and headless get the unsupported adapter with a clear message.
- **Screenshot retention:** with a fake writer, the 51st file deletes the oldest.
- **Console check:** `stdin_is_console` is injected into `CliApprover`, so `NUL` and pipes deny before the prompt.

### Desktop tests (Windows, opt-in)

- Marked `@pytest.mark.desktop`; `pyproject` gets `addopts = "-m 'not desktop'"`; run with `uv run pytest -m desktop`.
- They drive only `tests/helpers/target_window.py`, started as a subprocess with a unique title and killed by pid afterwards:
  - `list_windows` finds the window;
  - `ui_tree` finds the edit box and the button;
  - `set_value` then read back;
  - `type_text` then read back;
  - `invoke` on the button changes the title;
  - `focus_window` then the foreground check;
  - a monitor screenshot has the physical size of `monitors()[0]`.

### Owner acceptance (manual, like the 1a prompt check)

The developer provides `docs/plans/phase-1b-acceptance.md` with `run-tool` commands for Notepad:

1. `list_windows`;
2. `ui_tree` on Notepad;
3. `type_text` into the document;
4. `ui_tree` again to read the text back;
5. `screenshot`.

## 9. Dependencies

| Package | Version | Marker | Why |
|---|---|---|---|
| `uiautomation` | `>=2.0.29` (Aug 2025) | `sys_platform == 'win32'` | A thin wrapper over Windows UI Automation (via `comtypes`, its only dependency). Gives the tree, Invoke/Value patterns, runtime ids and input |
| `mss` | `>=10.2` (Apr 2026) | `sys_platform == 'win32'` | Fast screenshots with physical pixels and PNG output without Pillow. Use `mss.MSS()`; `mss.mss()` is deprecated in 10.x. Windows-only for now, because mss has no Wayland support |

## 10. Trial run (orchestrator, 2026-12-17, read-only, scratch environment, not in the project)

| | `uiautomation` 2.0.29 | `pywinauto` 0.6.9 |
|---|---|---|
| Dependencies | `comtypes` | `pywin32`, `comtypes`, `six` |
| Import time | 0.32 s | 1.10 s |
| List 5 top-level windows | 0.39 s | 0.04 s |
| Taskbar rect after import | `(0,1020,1920,1080)`, physical | same |
| Python 3.12 | clean | `SyntaxWarning: invalid escape sequence` in `keyboard.py` (an error in a future Python) |
| Last release | Aug 2025 | Jan 2025 |
| Side effect | sets process DPI awareness on import | same |

`mss` 10.2.0 grabbed monitor 1 at 1920×1080 with per-monitor awareness. The pixels were discarded and nothing was saved.

**Recommendation:** `uiautomation`. It is lighter, clean on 3.12, and close to the raw UIA concepts that the learning guide teaches. Its risk is a single maintainer; it is contained because only `windows.py` imports it.

## 11. Docs (part of done)

- **PROJECT_BRAIN and ROADMAP:** update as usual.
- **DECISIONS:** D15–D19 below.
- **LEARNING_GUIDE:**
  - Part 2 (concepts): UI Automation (the tree, patterns, runtime ids), DPI and physical pixels in practice, why elements and not coordinates, focus stealing, the occlusion check, why typing into a terminal or the real browser is a back door.
  - Part 3 (files): every new file.
  - Part 5 (interview Q&A): "how do you stop the agent typing into the wrong window?", "why not pywinauto?", "what can't you verify after a click, and what do you do about it?"
- **CLAUDE.md:** add `uv run pytest -m desktop` under Commands. The orchestrator makes this edit, since agents don't touch CLAUDE.md.

## 12. Decisions for the owner to approve

| # | Decision | Alternative rejected |
|---|---|---|
| D15 | The Windows UI Automation library is **`uiautomation`** (trial in §10) | `pywinauto`: heavier, warnings on 3.12, last release Jan 2025. Raw `comtypes`: a few hundred more lines for the same thing |
| D16 | **Elements, not coordinates.** No raw-coordinate input in 1b; `desktop.click` targets an element, after an occlusion check. No key combinations or hotkeys | `click_at(x, y)` now: the least reliable method and the hardest to approve meaningfully. Hotkeys: Win+R or Ctrl+Shift+Esc reach R3/R4 actions in one keystroke |
| D17 | A **fixed deny list** for desktop targets (§6), including **no input into VS Code and the user's real browsers** | A configurable list: one setting away from typing into a terminal |
| D18 | `invoke` and `click` report **`verified: null`** ("effect not checked; observe with `desktop.ui_tree`"). `set_value`, `type_text` and `focus_window` verify by reading back | Claiming success because no exception was raised. Inventing per-app post-conditions |
| D19 | The **developer and architect agents may run `pytest -m desktop`** on your live desktop. These tests touch only the Ghost-owned test window, but `type_text` and `focus_window` briefly take focus | Owner-only desktop runs: slower review loop |

## 13. Known limitations (to be documented)

- **A focus change during a chunk.** `type_text` re-checks focus between 32-character chunks, not between characters. If focus moves away in the middle of a chunk, the rest of that chunk can land in the other window. `set_value` (no focus needed) is preferred whenever the element supports it.
- **Foreground restrictions.** `SetForegroundWindow` can be refused by Windows' rules. `focus_window` then reports verified=False rather than retrying with tricks.
- **Elevated windows.** Windows (UIPI) blocks input from a normal process into an elevated window. Ghost reports the failure; it never runs elevated.
- **Full-screen screenshots** capture whatever is visible, including denied apps. They stay local (Phase 5 adds consent before any upload).
- **Runtime ids** can change if an app rebuilds its UI. The ref then fails with "element not found", and the caller must call `ui_tree` again.
