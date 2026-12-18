# Phase 1b review: Windows desktop

**Reviewer:** Principal Architect (`ghost-architect`)
**Plan:** [docs/plans/phase-1b.md](../plans/phase-1b.md) (approved 2026-12-17, D15–D19)
**Baseline:** `6313c4f`; all Phase 1b work is uncommitted on branch `phase-1b`

## Round 1 (2026-12-17)

**Verdict: CHANGES REQUIRED** (1 BLOCKER, 3 MAJOR, 2 MINOR, 2 NIT)

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 50 files already formatted
uv run pytest -q             -> 602 passed, 1 skipped, 15 deselected in 8.27s
uv run pytest -m desktop -q  -> 14 passed, 1 skipped, 603 deselected in 4.54s
                                SKIPPED test_desktop_live.py:193: Windows' foreground rules refused the focus change here
```

These match the developer's and the orchestrator's numbers.

All probes ran from the system temp directory and have been deleted. Under D19, they only did the following:

- read the desktop through the adapter (counts and policy verdicts only; no window titles or contents are printed here);
- started their own windows (`target_window.py`, a classic console running `python` that was minimized and not activated, and an owned popup) and killed them by pid;
- spawned windowless `cmd`/`python` children.

No input was sent to any window, and I checked that no probe window was left behind. `data/` has no screenshots from me.

### What was checked

- **Read in full:** every new file:
  - `security/desktop.py`;
  - `tools/desktop/{__init__,windows,unsupported,tools}.py`;
  - `tests/fake_desktop.py`, `tests/helpers/target_window.py`;
  - the four `test_desktop_*.py` files;
  - `docs/plans/phase-1b-acceptance.md`.
- **Read as diffs:**
  - code: `base.py`, `policy.py`, `approval.py`, `executor.py`, `platform.py`, `__main__.py`, `tools/__init__.py`, `pyproject.toml`;
  - tests: `test_approval.py`, `test_cli.py`, `test_platform.py`, `test_registry.py`;
  - docs: README, DECISIONS, PROJECT_BRAIN, ROADMAP, LEARNING_GUIDE.
- **Read the library itself:** `uiautomation.SendKeys` and `SendUnicodeChar`, to check the escaping claim against the code that actually runs.
- **Probes:**
  - the desktop root window as a `WindowRef`;
  - a console window's owner;
  - an owned popup from another process;
  - the pid-to-name cache;
  - the registration guard with container shapes;
  - the deny rules on shell-like targets.

### Plan conformance

Everything in §2–§11 is delivered, and nothing from later phases. In detail:

- the three carry-overs (Phase 1a A11, `stdin_is_console`, the every-argument approval test);
- the nine tools at the planned tiers;
- the adapter seam, with `uiautomation` and `mss` imported only, and lazily, by `windows.py`;
- the deny list as specified;
- re-checking before acting;
- 32-character chunks with focus and cancel checks;
- retention of the newest 50 screenshots;
- the opt-in live suite;
- the acceptance script;
- D15–D19 recorded.

The declared deviations are reasonable, and two of them improve on the plan:

- the whole-line re-check is stricter than the plan's five fields;
- the element's own process is checked as well as the window's. This is what saves the console case in A3.

### Findings

### A1 [BLOCKER] File Explorer and the Start/Search surfaces are program launchers, but they are allowed for input
- **Where:** `src/ghost/security/desktop.py:49-69` (`_input_denial`). The tests assert the hole as intended behaviour: `tests/test_desktop_policy.py:76-95` (`explorer` in `test_ordinary_apps_are_allowed`, and `test_explorer_is_allowed_unless_it_is_the_run_dialog`).
- **Problem:** the plan denies the Run dialog because typing there is "a shell tool by the back door". The same back door exists in places the list doesn't cover:
  - **File Explorer's address bar** runs what you type: `powershell -c …` or `cmd /c …` followed by Enter.
  - **Invoke on a file item in Explorer** opens it, which runs a `.exe`, `.bat` or `.lnk` that sits in a folder.
  - **The taskbar Start button** (also `explorer`), followed by **Search** (`SearchHost`, `StartMenuExperienceHost`), launches what you type when you press Enter.

  `type_text` allows `\n` (the Enter key) and `set_value` needs no focus at all. So one R2 approval is enough to run an arbitrary command line. CLAUDE.md classes an arbitrary shell as R4 (deny, never ask).
- **Evidence:** `check_target` on fake models (no windows touched), for both `type_text` and `invoke`:

  | Target | Result |
  |---|---|
  | `explorer` / `CabinetWClass` / Edit "Address" | ALLOWED |
  | `explorer` ListItem "setup.exe" | ALLOWED |
  | `explorer` / `Shell_TrayWnd` / Button "Start" | ALLOWED |
  | `SearchHost` Edit "Search box" | ALLOWED |

  I did not drive real Explorer, because D19 forbids input to non-Ghost windows. The address-bar and Invoke behaviour is standard Windows behaviour.
- **Recommendation:**
  1. Deny input (every action, not reading) to the shell processes: `explorer` (the whole process: taskbar, desktop, file windows, and the Run dialog with it, which makes the title/class special case redundant), `searchhost`, `searchapp`, `startmenuexperiencehost` and `shellexperiencehost`. Nothing in scope needs Explorer input. File work goes through `fs.*` (CLAUDE.md interaction priority: native API first).
  2. Update the tests that currently assert `explorer` is allowed.
  3. Add table rows for each process and an Address-edit `set_value`/`type_text`/`invoke` case.
- **Why it matters:** a deny rule has to follow the *capability* ("this text box launches programs"), not the name of one dialog. Every surface with the same capability is the same hole.

### A2 [MAJOR] The title/class rules and the credential read rule check the reference's root window, not the window the element really lives in
- **Where:**
  - `src/ghost/security/desktop.py:83-87`: the element's owner check reuses the *outer* window's `title` and `class_name` via `model_copy(update={"pid": ...})`.
  - `:88-92`: the read rule checks only the process names.
  - `src/ghost/tools/desktop/windows.py:393-410` (`_find`) and `:435-449` (`ui_tree`): both walk into every UIA child.
- **Problem:** UI Automation puts **owned top-level windows** (dialogs and popups whose owner is a window, even in another process) inside their owner's subtree. An element ref `e:<owner hwnd>:<runtime id>` therefore reaches a different top-level window, and the policy judges it against the owner window's title and class. Three consequences:
  - The Run-dialog rule (`#32770` + "Run") and the Settings rule ("Settings") don't fire when the target is reached through an owner.
  - `ui_tree` on an allowed window returns the content of any owned dialog. That includes `CredentialUIBroker` prompts, which are normally owned by the app that asked for credentials. Their non-password fields (user names) can be read, although the plan says credential UI is unreadable.
  - Input into those credential fields is still denied by the element-process check.
- **Evidence:** a probe with two Ghost-owned processes. Process A is `target_window.py`. Process B creates a `#32770` popup titled "Run", **owned by A's window**, with an EDIT inside. Process names were set to `explorer` in the adapter's cache, to simulate the real dialog:
  ```
  owner tree nodes 13 | nodes from the OTHER process: 3     (Window 'Run' #32770, Edit, TitleBar)
  window ref of the dialog      -> focus     DENIED: the Run dialog is off limits for input
  element ref via OWNER tree    -> type_text ALLOWED
  ```
- **Recommendation:** in `WindowsAdapter`'s tree walks (`ui_tree`, `_find`), don't descend into a child whose `NativeWindowHandle` is a **different top-level window** (`GetAncestor(h, GA_ROOT) == h != root`). Such a window can be reached only through its own `w:` ref, so the full policy applies to it.
  - This one check fixes both the input bypass and the read leak.
  - UWP content is unaffected: the `CoreWindow` is a child (not top-level) of its `ApplicationFrameWindow`.
  - Add a live test: an owned popup from a second Ghost helper process is not in the owner's `ui_tree`, and `e:<owner>:<popup rid>` is "not found".
- **Why it matters:** the policy can only reason about what the reference *names*. If the adapter lets one window's reference reach into another window, every per-window rule silently becomes a per-owner rule.

### A3 [MAJOR] The terminal rule misses shells that it was meant to cover
- **Where:** `src/ghost/security/desktop.py:29-38`; the docs claims at LEARNING_GUIDE 2.8f and Part 5 ("typing can't become a shell by the back door") and PROJECT_BRAIN's 1b limitations ("covered … by the terminal/conhost rules").
- **Problem:** the rule matches executable names only, so it misses several real cases:
  - **Classic console windows report their *client* as the owner.** `GetWindowThreadProcessId` on a `ConsoleWindowClass` window returns the attached program (for example `python`), not `conhost`. The window-level terminal rule therefore passes for any console app that is not itself a listed shell: a Python REPL, `node`, `ssh`, a distro launcher. The text area is denied only because its UIA element reports `conhost`. The console's title bar and system-menu items report the client's pid, so `click`/`invoke` on them are allowed.
  - **Missing names:**
    - `powershell_ise`, which is a PowerShell host;
    - VS Code forks with the same built-in terminal that D17 cites: `Cursor`, `Windsurf`;
    - common terminal emulators and SSH clients: `alacritty`, `wezterm-gui`, `ConEmu64`, `putty`.
- **Evidence:**
  - Probe 1: a self-started console (`conhost.exe python …`, minimized, not activated):
    ```
    console window: class='ConsoleWindowClass' owner_process='python'
    focus on console running python: ALLOWED
    TitleBar/MenuBar/MenuItem proc='python'; Window/Document proc='conhost'
    type_text into Document DENIED: terminals and shells are off limits for input
    ```
  - Probe 2: `check_target` returns ALLOWED for `type_text` and `invoke` on `powershell_ise` and on `Cursor`.
- **Recommendation:**
  1. Add a **class-name rule**, which doesn't depend on what the executable is called: deny input when the window's class (or the element's top-level class, after A2) is `ConsoleWindowClass`, `PseudoConsoleWindow`, `CASCADIA_HOSTING_WINDOW_CLASS` or `mintty`.
  2. Add `powershell_ise`, `cursor` and `windsurf`, plus the terminal emulators above.
  3. Add a table row for each.
  4. Correct the docs. They should say honestly that a name-based deny list can't be complete, and that `ui_tree`/approval is the backstop.
- **Why it matters:** "deny the things that execute typed text" is a deny list. The robust signals are the ones the attacker can't rename (a window class, or a capability as in A1), with names as a supplement.

### A4 [MAJOR] The pid → process-name cache outlives the process, in an adapter that lives for the whole process
- **Where:** `src/ghost/tools/desktop/windows.py:276,288-291` (`self._procs`, never invalidated); `src/ghost/tools/desktop/__init__.py:140` (`@functools.cache get_adapter`).
- **Problem:** Windows reuses pids. Once a pid has been looked up, every later window owned by a *new* process with the same pid gets the old name. For example, `notepad` is cached for pid P, Notepad exits, and a `cmd` window later gets pid P: it is reported as `notepad`, and every name rule in `security/desktop.py` lets input through. The same stale name goes into the approval line, so the human is shown the wrong process.
  - In today's CLI, each `run-tool` is a new process, and a target window keeps its pid alive while the window exists, so this is hard to hit.
  - It becomes live as soon as the executor is long-lived: the Phase 3 agent loop, or any in-process caller (the test session already shares one adapter).
- **Evidence:** a probe with windowless children:
  ```
  live: python
  after exit, cached: 'python' fresh: ''
  same adapter object next call: True
  ```
- **Recommendation:**
  1. Delete the cache. `OpenProcess` + `QueryFullProcessImageNameW` cost microseconds. If a cache is wanted, scope it to one `ui_tree` call.
  2. Add a unit test: an adapter whose `_w.process_name` returns different names on successive calls must report the latest.
- **Why it matters:** a cache key has to identify the thing it caches. A pid identifies a process only while that process is alive, which is exactly the "pid reused between policy and act" class you asked about.

### A5 [MINOR] `click` checks occlusion at one point and clicks at a point computed again
- **Where:** `src/ghost/tools/desktop/tools.py:251-260`; `src/ghost/tools/desktop/windows.py:540-545`.
- **Problem:** `_click` checks `element_at(x, y)`. Then `adapter.click(ref)` finds the element again, reads its live rectangle and clicks *that* centre. Nothing re-checks what is at the final point. This is the developer's open concern 4. The rect is bound by the approval line, so the window for a mismatch is small, but there is no check that the two points are the same.
- **Recommendation:** pass the checked `(x, y)` into the adapter (`click(ref, x, y)`). In `click_at`, run `element_at` once more immediately before `SetCursorPos` and refuse if it changed. Document the remaining gap of a few milliseconds.
- **Why it matters:** a check protects the action only if the action uses exactly what was checked.

### A6 [MINOR] Two steps of the acceptance script can't produce what they promise
- **Where:** `docs/plans/phase-1b-acceptance.md`, §3 (the fallback) and §6 row 3.
- **Problem:**
  - **§6 row 3** uses the placeholder `e:1234567:42.1`. The policy resolves the target *before* the approver runs, so this gives `denied: element: … not found` and never reaches "stdin is not a terminal".
  - **The §3 fallback** ("click on Notepad yourself, then run the command again") can't help. Running the command and answering `y` puts the console back in the foreground.
- **Recommendation:**
  - Row 3: say "use the real document ref from step 2, with Notepad still open".
  - §3: replace the fallback with "report it". If the document lists `value` in `patterns`, it can also offer `desktop.set_value` as a fallback (it needs no focus), labelled as not the acceptance check itself.
- **Why it matters:** the owner will run this literally. A step that fails for a reason unrelated to the feature reads as a bug, or hides a real one.

### A7 [NIT] `process_name` and `control_type` are not quoted in the identity line
- **Where:** `src/ghost/security/desktop.py:106-113`.
- **Problem:** titles, names and ids go through `!r`, but the process name doesn't. Executable names can contain spaces, quotes and parentheses (`notepad (pid 1) window 'x'.exe`). `printable()` still escapes control characters, so this is about readability only.
- **Recommendation:** `{window.process_name!r}` and `{element.process_name!r}`.

### A8 [NIT] The "covered by" error echoes the name of whatever is on top
- **Where:** `src/ghost/tools/desktop/tools.py:258`.
- **Problem:** if a credential prompt covers the click point, its element name ends up in the Observation. Read rules never apply to that name. From Phase 3 the Observation goes to the LLM.
- **Recommendation:** report only `control_type` and `process_name`, or apply the read rule first.

### Answers to the developer's open questions

1. **Notepad on Windows 11.** I didn't touch Notepad (it is the owner's step). The code handles both Value and Text read-back, and `focusable` is required, which is correct for `SendKeys`. The real risk is the foreground rule; see A6 for what the script should say.
2. **Process-name coverage, WebView2/UWP, Settings by title.** See A1 and A3 for coverage.
   - **WebView2:** hosted content (`msedgewebview2`) uses the app's own profile, not the user's browser, so allowing it is consistent with the plan.
   - **UWP/Settings:** the element-process check (`SystemSettings`) is what actually protects Settings content. The title rule only guards `focus_window` on the frame, which is harmless, and it is English-only. Keep it, but don't rely on it.
3. **Churn from whole-line binding.** It is acceptable and the safer direction. Rect binding can cause refusals in scrolling views; it is documented.
4. **`click` is not atomic.** See A5.
5. **`process_chain` via Toolhelp.** It is sound: pid reuse only adds pids, which is the safe direction. A `GetConsoleWindow()` handle check would be cheap defence in depth, but the name rules plus A3's class rule cover Ghost's console.
6. **`_marker_of` with Optional.** It holds. I probed `list[ElementRef]`, `Optional[list[ElementRef]]`, `Union[ElementRef, int]` and `ElementRef.click | ElementRef.type_text`. The guard rejects all four, so none of them can register.

### Things that are right (keep them)

- **Escaping is sound.** In `uiautomation.SendKeys`, `{` is the only way into the key syntax, and `(`/`)` matter only while a key is held, which escaped text can never cause. Characters go out as `KEYEVENTF_UNICODE` (`VK_PACKET`), so no modifier is involved. The test drives the real parser with recorders, plus an exhaustive check over short strings and a control case showing that unescaped `{Win}r` presses VK_LWIN. That is the right way to prove it.
- **`resolve_target` fails closed** on any exception. An unknown owner process (elevated, or pid 0) is denied for input. The desktop root (`w:65548`) is rejected as "not a top-level window" (probed).
- **The element's own process is checked**, as well as the window's. It turned the console case in A3 from a bypass into a near miss.
- **`stdin_is_console`** uses `GetConsoleMode` and is tested by subprocesses with real `NUL` and pipe stdin. It closes the Phase 1a NUL finding behind the platform seam.
- **Audit-before-act, re-resolve after approval, and the tool's own re-check** are all exercised by executor-level tests. These include the five-property parametrised swap that happens after the `started` row is written.
- **The every-argument approval test** fails if a new R2 tool or argument is added without a variant.

### Docs

The docs are accurate apart from what A1–A4 require:

- LEARNING_GUIDE 2.8f and the "wrong window" answer in Part 5 overclaim. After the fixes, state the capability rule (A1), the class rule (A3) and the honest limit (a name list can't be complete).
- PROJECT_BRAIN's console bullet needs the correction from A3.

Everything else (built vs planned labels, the test counts, D15–D19, the limitations list) matches what I verified.

### Later (not findings)

- **Before Phase 3, or before batch approvals for desktop actions:** consider an **allow-list** of apps for input, instead of, or as well as, the deny list. Once an LLM chooses the targets, "everything except a list" is the wrong default.
- **Enter in messaging apps** (Teams, Slack, Outlook, WhatsApp) sends a message, which is R3 in CLAUDE.md. It is harmless while every desktop action is approved one by one, but it matters when batching arrives.
- **`ui_tree` returns values from terminals and other apps,** which can contain tokens printed on screen. Phase 3's untrusted-data wrapping, and possibly redaction, should cover it.

## Round 2 (2026-12-17)

**Verdict: CHANGES REQUIRED** (A1–A8 are fixed. There are new findings: 1 BLOCKER, 1 MAJOR, 1 MINOR and 1 NIT.)

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 51 files already formatted
uv run pytest -q             -> 768 passed, 1 skipped, 16 deselected in 9.04s
uv run pytest -m desktop -q  -> 15 passed, 1 skipped, 769 deselected in 4.88s
                                SKIPPED test_desktop_live.py:194: Windows' foreground rules refused the focus change here
```

These match the orchestrator's and the developer's numbers.

Probes ran from the system temp directory and have been deleted. Under D19, each one did only the following:

- started its own windows: the `target_window.py` helper; a minimized, non-activated console running `python`; owned `#32770` popups (one titled, one untitled); a combo-box window; and a common Open dialog in its own process, pointed at an empty temp folder;
- read them through the adapter and asked the policy for verdicts;
- killed them by pid.

Nothing was typed or clicked, and no title or file name from any other window is recorded here. I checked afterwards that no probe window was left behind.

### Previous findings

| ID | Status | How I checked |
|---|---|---|
| A1 Explorer/Start/Search | **Fixed** for those processes | Fakes: `type_text` is denied for `explorer` (`CabinetWClass` Address, `Shell_TrayWnd` Start, `#32770` "Run"), `SearchHost`, `StartMenuExperienceHost` and `ShellExperienceHost`; reading is unchanged. The *capability* is still reachable through a component that runs inside other processes: see **A9** |
| A2 owned windows | **Fixed** | Live probe. An owned "Run" popup from another process: 0 of its nodes appear in the owner's tree, and its element addressed through the owner's hwnd is "element not found". Through its own `w:` ref it is judged by its own process. The new live test covers this and failed before the fix (developer's claim; the code path matches) |
| A3 terminals | **Fixed** | Live probe on a classic console running `python`: `focus` is now denied ("terminals and shells"), and so are `click` on its TitleBar and MenuItem (python pid) and on the Document (conhost). `powershell_ise`, `cursor`, `windsurf`, `alacritty`, `wezterm(-gui)`, `conemu(64)` and `putty` are listed. The docs now say a name list can't be complete |
| A4 pid cache | **Fixed** | `_procs` is gone. `test_process_names_are_never_cached_because_pids_are_reused` fails if a cache comes back |
| A5 click point | **Fixed** | `click(ref, x, y)`. The adapter calls `element_at` again on the same point through the shared `is_target_or_inside`, and the unit test covers changed, descendant and nothing at the point. The gap of a few milliseconds is documented |
| A6 acceptance script | **Fixed** | §6 row 3 uses the real ref and explains why. §3 states the limit honestly, and offers `set_value` as a separate, labelled experiment |
| A7 quoting | **Fixed** | Process names go through `!r` in the identity line |
| A8 "covered by" | **Fixed** | It reads `another <type> element of '<process>'`. There is no name, and the process is left out when it is credential UI (`readable_process`); this is tested |

### The developer's questions

**(a) Can the A2 skip hide ordinary content?**

- **Combo boxes.** A Ghost-owned window with a classic `CBS_DROPDOWNLIST` combo box gives the same nodes with and without the skip (`['ComboBox']`). A collapsed combo box never exposed its list anyway.
- **UWP apps.** While a UWP app is shown, its `CoreWindow` is a *child* HWND of the `ApplicationFrameWindow` (`GA_ROOT` = the frame), so the skip keeps it. No UWP frame was open during my run, so I could not compare node counts live.
- **The real cost is discoverability:** see **A11**.

**(b) Is denying the whole Explorer process right?**

Yes. Nothing in scope needs Explorer input, and file work goes through `fs.*`. But the process rule is necessary, not sufficient. The dangerous part (the address band) is a shared shell component that also runs inside every app that shows an Open or Save dialog. See A9.

**(c) Does the class rule apply when the element belongs to another process?**

It applies the **top-level** window's class to both owners (the element entry copies the outer window's `class_name`). Since A2, an element is always inside its ref's top-level window, so this is correct for console, Windows Terminal and mintty windows.

It does *not* see a console reparented as a child HWND inside another app's window (ConEmu-style hosts). There the element-process rule (`conhost`) catches it. The fix proposed in A9 (the element's own Win32 class chain) would cover this case structurally as well.

### New findings

### A9 [BLOCKER] The Explorer address band, which launches programs, is also inside every app's common Open/Save dialog
- **Where:**
  - `src/ghost/security/desktop.py:68-88`: every rule is keyed on the process name or the *top-level* class;
  - `src/ghost/tools/desktop/windows.py:336-386`: `_info` doesn't record the element's Win32 host classes.
- **Problem:** A1 closed the Explorer *process*, but the component that runs what you type is the shell's address band (`Address Band Root` / `Breadcrumb Parent`). The common item dialog (`GetOpenFileName`/`IFileDialog`) hosts that same component **in the calling app's process**, and its window class is the ordinary `#32770`.
  - In any allowed app that can show an Open/Save dialog, a caller can click the breadcrumb bar, which turns it into an edit box, then `type_text` a command line and `\n`.
  - That is the A1 capability (an arbitrary command at one decisive R2 approval) through a different door.
- **Evidence:** a live, read-only probe on a common Open dialog opened by my own `python` process, on an empty folder. The dialog's window is `class '#32770' process 'python'`. Its tree contains:
  ```
  depth 3 Pane    class='Address Band Root'  | click: ALLOWED | set_value: ALLOWED
  depth 5 Pane    class='Breadcrumb Parent'  | click: ALLOWED | set_value: ALLOWED
  depth 6 ToolBar class='ToolbarWindow32'    | click: ALLOWED | set_value: ALLOWED
  ```
  Fakes give `notepad` / `#32770` → ALLOWED. I did not type a command, because D19 allows no input outside `target_window.py`. That the address band runs typed commands is standard Windows behaviour (it is the same band as in Explorer, and a well-known kiosk-breakout route). The developer should confirm the *denial* with a Ghost-owned dialog, without running anything.
- **Recommendation:** make the rule follow the component, not the process.
  1. In the adapter, record for each element the Win32 class names on the path from its nearest native HWND up to its top-level window. `GetParent` through ctypes is cheap and needs no extra UIA calls. Store them as, for example, `ElementInfo.host_classes`.
  2. In `check_target`, deny every input action when that chain contains `Address Band Root` or `Breadcrumb Parent`.
  3. Apply `_TERMINAL_CLASSES` to the same chain. That also closes (c) structurally.
  4. Keep the File name box and the rest of the dialog allowed, because saving a file is a legitimate future task.
  5. Tests: a table row in `test_desktop_policy.py`, and a live test in which the Ghost-owned helper opens a common dialog. The test asserts that `click`/`set_value`/`type_text` on the address-band elements are **denied before any prompt**, and that the File name edit is still allowed.
- **Why it matters:** the same capability can be packaged as a reusable component. A rule keyed on the host *process* misses every other program that embeds that component.

### A10 [MAJOR] Keystroke forwarders and launchers outside the list
- **Where:** `src/ghost/security/desktop.py:33-57`.
- **Problem:** these built-in or very common programs turn Ghost's input into keystrokes or launches elsewhere. Fakes return ALLOWED for `type_text` on each of them:
  - **On-screen keyboards** (`osk`, `TextInputHost` for the touch keyboard and emoji panel). Their windows don't take activation, so clicking a key sends that keystroke to **whatever is in the foreground**. While the owner runs Ghost from a terminal, that is the terminal. The keystrokes then reach the shell after Ghost exits, and `type_text`'s focus check is bypassed entirely.
  - **Remote and virtual machine consoles** (`mstsc`, `msrdc`, `vmconnect`, `VirtualBoxVM`, `vmware`, `vncviewer`). Input goes into another machine whose UI Ghost can't see, including its shells.
  - **Launchers** (`ShellHost`, which hosts Quick Settings' system toggles on current Windows 11 builds; PowerToys Run `PowerToys.PowerLauncher`, where `>` runs a shell command; Command Palette `Microsoft.CmdPal.UI`).

  Each needs the program to be open already: Ghost can't launch them, because Explorer and Start are denied. That is why this is MAJOR and not BLOCKER.
- **Recommendation:**
  1. Add `osk`, `textinputhost`, `mstsc`, `msrdc`, `vmconnect`, `virtualboxvm`, `vmware`, `vncviewer`, `shellhost`, `powertoys.powerlauncher` and `microsoft.cmdpal.ui`.
  2. Add a row for each in `INPUT_DENIED`.
  3. In LEARNING_GUIDE 2.8f, name the two capabilities ("turns clicks into keystrokes for another window", "forwards input to another machine") next to "runs what is typed", so the reasoning extends to programs not on the list.
- **Why it matters:** the focus check guards *where Ghost's own keystrokes go*. A program that manufactures keystrokes for a different window, or another machine, steps around it.

### A11 [MINOR] Untitled owned popups can no longer be found
- **Where:**
  - `src/ghost/tools/desktop/windows.py:293-304` (`_children` skips them);
  - `:433-442` (`windows()` drops untitled windows);
  - PROJECT_BRAIN's Phase 1b limitations ("use its own `w:` ref").
- **Problem:** after A2, an owned popup appears only under its own `w:` ref. But `list_windows` hides untitled windows, so an untitled owned popup can't be discovered at all: menus, flyouts, some pickers. This affects function, not security. The docs tell the caller to "use its own `w:` ref", which it has no way to learn.
- **Evidence:** live probe with an untitled owned `#32770` popup: `in owner's tree=0 | in list_windows=False`. Through its own ref it is readable and is judged correctly.
- **Recommendation:** in `ui_tree`, emit a **stub** for each skipped owned window, for example `{"control_type": "Window", "owned_window": "w:<h>", "depth": d}`, with no name, value or children. The caller can then call `ui_tree` on it, under the full policy. Add the stub to the live owned-popup test.

### A12 [NIT] One assertion in the owned-popup live test can't fail
- **Where:** `tests/test_desktop_live.py:248`.
- **Problem:** `all(n["window_ref"] == owner.ref …)` is true by construction (the adapter builds `window_ref` from the root hwnd). The real guard is line 249, which only looks at `automation_id == "100"`.
- **Recommendation:** assert `not [n for n in own_nodes if n["pid"] == popup.pid]`.

### Other launchers the orchestrator asked about

- **Jump lists, the Win+X menu, the notification centre:** they are hosted by `explorer`, `StartMenuExperienceHost` and `ShellExperienceHost`, which are all denied now. Opening them also needs a right-click or a hotkey, which Ghost doesn't have.
- **Quick Settings** (`ShellHost` on current builds): not denied; see A10.
- **Settings deep links and `ms-…:` URIs typed into other apps' fields:** they launch only where something turns text into a launch: an address band (A9), or a link the caller then clicks. A deny list is the wrong tool for that. See Later.
- **Microsoft Store:** installing is a consequential action (R3-like). See Later, together with messaging apps.
- **A2's effect on the re-check:** the policy, the re-check and the action all go through the same `_find`/`_children`, so they agree. Refs from round-1-style owner trees now give "not found" (fail closed).

### Later (not findings)

- *(carried over)* an **allow-list** of apps for input before an LLM picks the targets; Enter in messaging apps, and Store installs, as R3; `ui_tree` values that may contain secrets.
- **Text that is itself an action.** A UNC path (`\\host\share`) typed or set into a path field in almost any app makes Windows authenticate to that host (an NTLM hash leak). `ms-settings:` and other URI schemes launch handlers wherever an app treats them as links. When the LLM arrives, consider a policy check on the *text* of `set_value`/`type_text` (UNC paths, URI schemes) as well as on the target.

## Round 3 (2026-12-17)

**Verdict: CHANGES REQUIRED, escalated to the owner** (no fix rounds remain).

A9–A12 are fixed. One new BLOCKER (A13), one MINOR (A14) and one NIT (A15).

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 52 files already formatted
uv run pytest -q             -> 855 passed, 1 skipped, 17 deselected in 8.79s
uv run pytest -m desktop -q  -> 16 passed, 1 skipped, 856 deselected in 10.40s
                                SKIPPED test_desktop_live.py:195: Windows' foreground rules refused the focus change here
```

These match the orchestrator's and the developer's numbers.

Probes ran from the system temp directory and have been deleted. Under D19, they only did this:

- started common Open, Save and folder-picker dialogs in my own `python` processes, on an empty temp folder (the folder picker through Tk's `askdirectory`, which uses `IFileOpenDialog`);
- read them through the adapter, Win32 class names (`EnumChildWindows`) and policy verdicts;
- killed them by pid.

Nothing was typed or clicked. No title or path from any other window is recorded here, and no probe window was left behind.

### Previous findings

| ID | Status | How I checked |
|---|---|---|
| A9 address band | **Fixed** | Live, on all three dialog variants (Open, Save, folder picker). 9, 9 and 11 band nodes; `click` is DENIED on every one of them ("the shell's address bar runs…"). The **hidden** edit box that the band switches to when edited is not in the tree until it becomes visible. Reached directly through its HWND, its `_ancestor_classes` chain contains `Address Band Root`, so it is denied whenever it is visible. The live test `test_the_address_bar_in_an_open_dialog_…` reproduces this with a Ghost-owned helper |
| A10 forwarders and launchers | **Fixed** | All eleven names are in `_KEYSTROKE_FORWARDERS`, which is checked in `_input_denial` before the system-tool and browser rules, with table rows |
| A11 untitled owned popups | **Fixed** | `ui_tree` emits one stub per skipped owned window: `owned_window: "w:<h>"`, empty `ref`/`name`/`value`, zero rect. An empty ref can't reach a tool: `ElementRef`'s pattern rejects `""` at validation (covered by the existing malformed-ref test `""`), and the `owned_window` ref goes through the full policy through `ui_tree` |
| A12 weak assertion | **Fixed** | Now `not [n for n in own_nodes if n["pid"] == popup.pid]` |

### The orchestrator's checks

- **Can `_ancestor_classes` be cut short or fooled?**
  - **Not in practice.** `_find` only finds elements at most 16 levels down, so the upward walk takes at most 17 steps, well under the cap of 40. It walks the same UIA view that `_find` walked down. A `ClassName` that raises is a COM error, which `_ui()` turns into a denial.
  - The theoretical gap (the bound is hit, or the walk reaches the root before the window) returns a *partial* chain instead of failing. See A15.
  - The app can't hide the band: its classes are set by the shell component, not by the caller. A class that merely looks like one only causes an extra denial.
- **The Save and folder-picker variants:** they contain the same band and are covered (table above).
- **Can the empty-ref stub reach a tool?** No (table above).

### New findings

### A13 [BLOCKER] The common Open/Save dialog is a file manager in any app's process, so the desktop tools get around `GHOST_ALLOWED_ROOTS`
- **Where:** `src/ghost/security/desktop.py:111-142`, which denies only the address band (A9) inside these dialogs.
- **Problem:** A9 closed the band, but the rest of the dialog is still a full shell file browser. It runs in an ordinary app's process, so it is allowed (ASK):
  - the folder tree (This PC, drives, user folders);
  - the item list;
  - the **File name** box, which accepts a full path, followed by Enter.

  Through any allowed app that shows one of these dialogs, a caller can reach **any path the user can**:
  - **Read:** open `…\.ssh\id_rsa`, a browser `Login Data` file, or anything outside the roots in Notepad, then `ui_tree`/`read_value` it. Those reads are R1, so they need no approval.
  - **Write:** Save As to any path. That includes overwriting a user's document (data loss, R3) and writing a `.bat` into `…\Start Menu\Programs\Startup` (code runs at the next logon).

  CLAUDE.md limits filesystem access to the allowed roots and denies paths outside them (R4). A1 denied Explorer as a whole on the grounds that "file work goes through `fs.*`". This dialog is the same browser hosted by another process.

  I should have raised this in round 2, when I first examined this dialog. I looked only at the band.
- **Evidence:** live probes on Ghost-owned Open, Save and folder-picker dialogs (process `python`, class `#32770`):
  ```
  [open]   markers: Address Band Root, Breadcrumb Parent, ComboBoxEx32, DUIViewWndClassName, DirectUIHWND, SHELLDLL_DefView
           ComboBox/Edit (File name)  set_value: ASK   | list/tree items: 27, click: ASK
  [save]   same markers                                  | list/tree items: 24, click: ASK
  [folder] same markers (no ComboBoxEx32); Edit (folder) set_value: ASK | list/tree items: 17, click: ASK
  ```
  The developer's own live test asserts `ASK` for the File name box. I did not type a path or open a file (D19). That the file-name box and the folder tree navigate anywhere is standard dialog behaviour.
- **Recommendation (small; it extends the A9 mechanism from the element's chain to its window):**
  1. In the adapter, set `WindowInfo.hosts_shell_browser` when the top-level window has a descendant HWND of class `SHELLDLL_DefView` or `Address Band Root` (one `EnumChildWindows`, which all three variants pass).
  2. In `check_target`, deny **every input action** in such a window, with the reason "a file dialog browses the whole disk; file work goes through fs.*". Reading stays allowed.
  3. Tests: a table row, and extend the Open-dialog live test so the File name box, a tree item and a list item are all denied before any prompt.
  4. A later phase can add a narrow exception ("type a file name that passes `resolve_in_roots`") if a real use case appears. Nothing in 1b needs these dialogs, and the Notepad acceptance types into the document, not into a dialog.
- **Does per-action approval mitigate it now?**
  - **Partly.** Every input step is its own R2 prompt, the prompt honestly shows the target and the full text (for example `type 'C:\\Users\\…\\Startup\\a.bat\n' into 'python' … Edit 'File name:'`), and there is no LLM and no batch approval yet. Today only a human at the console can start the chain, and they see each step.
  - **What the prompt doesn't cover.** The *read* half needs only one approval (open the file), and everything after it is R1 with no prompt. From Phase 3, an injected model gets a direct route to the credential files that `fs.*` refuses even inside the roots.
  - So it is tolerable on this branch while the CLI is the only caller. It must be closed before Phase 3, and preferably before merging.
- **Why it matters:** the filesystem scope check guards the `fs.*` door. Any UI that can browse or name files (Explorer, file dialogs, an app's own "open path" box) is a second door to the same disk, so the rule has to cover the capability, not just the tool family.

### A14 [MINOR] The A9 live test would type into the dialog for real if the denial ever regressed
- **Where:** `tests/test_desktop_live.py:317-325`. `env` uses `FakeApprover(approve=True)`.
- **Problem:** the loop sends `click`, `set_value` and `type_text "calc\n"` to address-band elements, and relies on the policy to deny them. If a later change broke A9, the yes-approver would approve. Ghost would then click the band and type `calc⏎` into it, launching a program on the owner's live desktop, which goes outside D19's "Ghost-owned window only".
- **Recommendation:** set `env.approver.approve = False` before the loop. The assertions still hold (`status == "denied"` with "address bar", and no requests). A regression then fails as "not approved" without acting. Apply the same pattern to the A13 test.

### A15 [NIT] `_ancestor_classes` doesn't fail closed when it stops early
- **Where:** `src/ghost/tools/desktop/windows.py:309-321`.
- **Problem:** if the cap is hit, or `GetParentControl()` returns `None` before the walk reaches `hwnd`, it returns a partial chain that the policy then trusts. This can't happen today (see the checks above), but the policy depends on this function.
- **Recommendation:** raise `ToolError("could not trace the element to its window")` when the loop ends without reaching `hwnd`; the policy turns that into a denial.

### Summary for the owner

- **What's needed:** A13 (BLOCKER). It is the same kind of fix as A9, scoped to the window instead of the element chain, about 20 lines plus tests. A14 and A15 are one line each.
- **What's solid:** the deny rules now follow capabilities as well as names (terminal classes, the shell's address band, keystroke forwarders), owned windows can't be reached through their owner's references, and the pid cache is gone. I verified every earlier finding live.
- **If you accept A13 for now instead of fixing it:** record it as a known limitation, "file dialogs in other apps can reach any path, mitigated only by per-action approval", and make closing it the first item of Phase 2/3. Don't connect an LLM or add batch approvals for desktop input until it is closed.

## Round 4 (2026-12-18)

**Verdict: APPROVED** (no BLOCKER or MAJOR open; 3 new MINOR: A16, A17, A18).

This round is the one-time exception to the two-round limit that the owner chose after round 3.

**Condition for Phase 3:** approval covers Phase 1b as it stands, with a human starting every call and approving every input step. The input **allow-list**, a "Later" item since round 1, should be decided before an LLM or batch approval is connected. A16 shows why.

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 52 files already formatted
uv run pytest -q             -> 879 passed, 1 skipped, 19 deselected in 8.69s
uv run pytest -m desktop -q  -> 18 passed, 1 skipped, 880 deselected in 15.26s   (run alone)
                                SKIPPED test_desktop_live.py:198: Windows' foreground rules refused the focus change here
```

These match the orchestrator's and the developer's numbers. The skipped test means that moving the foreground between two windows is still not shown to work on this machine.

Probes: seven dialog variants, each in my own `python` process on an empty temp folder, read through the adapter and judged by the policy, then killed by pid. I also ran a fake-adapter executor probe and counted child windows of the windows that were open. Nothing was typed, clicked or focused. No titles are recorded. My probe folder is deleted and no probe window is left.

### Previous findings

| ID | Status | How I checked |
|---|---|---|
| A13 file dialogs | **Fixed** for the common item dialog | Live: Open, the **folder picker** (Tk `askdirectory`, not run by the developer) and the Explorer-style dialog with a hook are all flagged. `focus` on the window, and `type_text` on every Edit, TreeItem, ListItem and Button sampled (up to 6 of each type), are DENIED. The developer's live tests cover Open and Save with all four element tools, and reads still work. Older Windows pickers are not covered: **A16** |
| A14 yes-approver | **Fixed** | The live tests that expect a policy denial set `approve = False` |
| A15 partial chain | **Fixed** | `_ancestor_classes` raises when it doesn't reach the window. Unit tests cover an early root and a walk longer than the cap |

### The orchestrator's checks

- **Folder picker / `IFileOpenDialog`:** covered (above).
- **Does a failed scan fail closed?** No: **A17**. I found no way to exploit it.
- **Can the `False` default hide a missed scan?** Not on Windows, where `_window_info` is the only place that builds a `WindowInfo` and it always sets the field. It could in the Phase 1c adapter: A17.
- **Is the scan repeated just before acting?** It runs again, but its result is ignored: **A18**. The full policy does run again *after* the approval, so the time spent at the prompt is covered.
- **While a dialog is still being built:** in all three covered variants, the window was already flagged the first time it appeared in `list_windows`.
- **Does the rule block ordinary apps?** I saw no sign of it, on limited evidence:
  - Only 4 windows were open. The one flagged belonged to `explorer`, which is denied anyway. The largest had 4 descendants, against a cap of 5000.
  - The Ghost-owned test window still accepts input in the live suite.
  - **Notepad is reasoned, not tested.** To my knowledge its window has an editor control and XAML hosts, and no `SHELLDLL_DefView` or `Address Band Root`. Its Save As dialog is a separate top-level window, which `EnumChildWindows` on Notepad's window does not visit. The owner's acceptance run is the real check.

### New findings

### A16 [MINOR] Windows' older file and folder pickers are not recognised
- **Where:** `src/ghost/tools/desktop/windows.py:50` (`_BROWSER_CLASSES`).
- **Problem:** two older system dialogs contain neither marker class, so input to them is still ASK:
  - `GetOpenFileName` with a hook and without `OFN_EXPLORER` (the pre-Explorer dialog), which has a File name box;
  - `SHBrowseForFolder`, the folder tree many older programs and installers use. With `BIF_BROWSEINCLUDEFILES` it lists files too.

  My round-3 recommendation named only the two marker classes, and I tested only the modern dialogs, so this gap comes from my advice.
- **Evidence:** live, Ghost-owned:
  ```
  ofn-hook-oldstyle  flagged=False  focus=ASK  Edit, ListItem, Button: ASK
  shbrowse (3 modes) flagged=False  focus=ASK  Edit, TreeItem, Button: ASK
  ```
- **Why MINOR when A13 was a BLOCKER:** A13's dialog is in nearly every app, Notepad included. These appear only in older programs. Closing them also would not close the class: any program with its own path box, or a third-party file manager, offers the same reach, and no list of window classes can recognise those. The docs already say so for custom pickers. What limits all of them today is the per-action prompt. What would close them is the allow-list. If you weigh this differently, it is the finding to challenge.
- **Recommendation:** name these two dialogs in PROJECT_BRAIN's A13 limitation now. Recognising them is optional if the allow-list is coming. If it isn't, add detection with live tests built from Ghost-owned dialogs.
- **Why it matters:** "deny what we recognise" leaves open whatever we haven't met yet.

### A17 [MINOR] The browser scan reports "no browser" when it fails
- **Where:** `src/ghost/tools/desktop/windows.py:189-205`; `src/ghost/tools/desktop/__init__.py:82-85`.
- **Problem:** the docstring, PROJECT_BRAIN and LEARNING_GUIDE say the scan fails closed. That is true only for the 5000 cap. If the window is gone, nothing is visited and the answer is `False`. If the callback raises, ctypes swallows the exception, the scan stops and the answer is `False`. The model field also defaults to `False`, while its comment says an adapter that can't tell must say `True`.
- **Evidence:**
  ```
  dead handle                                               -> False
  callback raises on a window that does host a browser      -> False   (normal scan of it: True)
  ```
  For a dead window the later element lookup fails anyway, and I know of no way for a caller to make the callback raise.
- **Recommendation:** treat an exception in the callback as a hit, and return `True` if the window no longer exists after the scan. Make `hosts_shell_browser` a **required** field, so the Linux adapter has to answer it. Add a unit test for each case.
- **Why it matters:** a check that answers "safe" when it could not look is not a check.

### A18 [MINOR] The re-check before acting scans again but ignores the answer
- **Where:** `src/ghost/tools/desktop/tools.py:71-77` (`_recheck`).
- **Problem:** `_recheck` looks the target up again, then compares only the identity line. `hosts_shell_browser`, `host_classes` and `is_password` are not in that line, so a change in them after the last policy check goes unnoticed.
- **Evidence:** through the real executor with the fake adapter, each property switched on right after the `started` audit row:
  ```
  hosts_shell_browser -> status=ok, acted=True
  is_password         -> status=ok, acted=True
  host_classes        -> status=ok, acted=True
  ```
  The gap is only the audit write plus one element lookup, and a caller does not control its timing.
- **Recommendation:** call `check_target(window, element, marker_action, ctx.ghost_pids)` in `_recheck` and turn `TargetDenied` into `ToolError(..., denied=True)`. Turn the probe above into a parametrised test.
- **Why it matters:** fresh information is already in hand at the moment of acting, so use it.

### Docs

- Correct "fails closed" (A17) and name the older pickers (A16).
- Add one consequence of A13: Ghost can't press **Cancel** in a file dialog either. If one of its clicks opens a dialog, the owner has to close it.

### What remains

1. **The owner's Notepad acceptance** (`docs/plans/phase-1b-acceptance.md`) has not been run. It is part of the phase's acceptance, and it is the only check of Notepad itself and of a desktop prompt on a real console.
2. **A16–A18** can go in now as a small change or be carried into the next phase. A17's required field should land before the Phase 1c adapter is written.
3. **The allow-list decision** comes before Phase 3.

## Round 5 (2026-12-18)

**Verdict: APPROVED** (A17 and A18 fixed, no new findings; A16, MINOR, stays open by the owner's choice).

Scope: only the uncommitted follow-up on top of `ff2bb7a`.

### Verification (run by the reviewer)

```
uv run ruff check .          -> All checks passed!
uv run ruff format --check . -> 53 files already formatted
uv run pytest -q             -> 895 passed, 1 skipped, 19 deselected in 8.84s
uv run pytest -m desktop -q  -> 18 passed, 1 skipped, 896 deselected in 14.79s   (run alone)
                                SKIPPED test_desktop_live.py:198: Windows' foreground rules refused the focus change here
```

These match the reported numbers. The two-window focus test skipped in my run. I did not see the 19-pass run the developer reports.

### Findings

| ID | Status | How I checked |
|---|---|---|
| A17 failed scan | **Fixed** | Round-4 probe again, with the real `EnumChildWindows`: a dead handle now gives `True` (was `False`). With a callback that raises, all 15 top-level windows that have children give `True`, including the 13 that a normal scan clears. A normal scan flags 2 of 221 top-level windows, so the stricter code has not started flagging everything. `hosts_shell_browser` has no default any more |
| A18 re-check | **Fixed** | Round-4 probe again, through the real executor with the fake adapter, for all five tools: see below |
| A16 older pickers | **Open**, MINOR | Left to the Phase 3 allow-list decision. PROJECT_BRAIN names both dialogs |

A18, each property switched on right after the `started` audit row:

| Change | focus_window | invoke | click | set_value | type_text |
|---|---|---|---|---|---|
| none | acts | acts | acts | acts | acts |
| `hosts_shell_browser` | denied | denied | denied | denied | denied |
| `is_password` | acts | acts | acts | denied | denied |
| address band in `host_classes` | acts | denied | denied | denied | denied |

The "acts" cells in the last two rows are correct: the password rule covers only text actions, and `focus_window` has no element to check.

**Each caller passes its own action.** I recorded what `_recheck` hands to `check_target`: `focus`, `invoke`, `click`, `set_value` and `type_text`, each from its own tool, matching the markers in `tools/base.py`.

**Docs match the code.** The "fails closed" wording is now true, the A17 and A18 limitations are gone, and the older pickers and the "can't press Cancel" consequence are listed.

### Still open for the owner

- **The Notepad acceptance** (`docs/plans/phase-1b-acceptance.md`) is still listed as to do in PROJECT_BRAIN, before the merge. My approval does not replace it: no review round has tested Notepad, or a desktop approval prompt on a real console.
- **The allow-list decision** (with A16) comes before an LLM or any batch desktop approval is connected.

My probe script is deleted, nothing was typed, clicked or focused by it, and no window titles are recorded.
