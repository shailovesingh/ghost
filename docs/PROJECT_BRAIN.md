# Project Brain

The single page to read first: what Ghost is, why it exists and exactly where it stands today. Update the **Current state** and **Log** sections at the end of every phase.

## Vision

Ghost is a **personal AI computer-use agent**. You tell it what you want in plain language, and it does the work on your own computer, the way a careful human assistant would:

- "Find all PDF files in my Downloads folder."
- "Organize my Downloads folder by file type."
- "Open my browser, search for the latest AI engineering news and summarize it."
- "Find the invoice from March and move it to Documents/Invoices."
- "Look at my screen and explain what's displayed."

It is **not a chatbot that tells you how** to do things. It *does* them. It then **checks that they actually happened** and **asks before anything risky or irreversible**.

## Who it's for

One user, on their own machine: a personal assistant, not a multi-tenant SaaS. That shapes many decisions: everything runs locally, data stays local, and security means protecting the user *from the agent's mistakes and from malicious content it reads*.

## Product principles

1. **Actually completes tasks.** Success is measured by verified outcomes on the real computer, not by convincing text.
2. **Safe by construction.** The AI model never touches the OS directly. Deterministic code decides what's allowed, and the human approves anything consequential.
3. **Observable.** Every action is logged and auditable; the user can see what happened and why.
4. **Interruptible.** The user can stop it at any moment.
5. **Windows-first, Linux-ready.** Windows 11 is the primary platform. Ubuntu GNOME (Wayland) comes later through the same interfaces.

## Current state (updated 2026-12-18)

**Phase 0 (Foundation): done and committed (`8a29e5c`).**
**Phase 1a (secured filesystem tools): implemented and tested on Windows. Architect-approved in review round 3 after two fix rounds (findings A1-A10 fixed); see `docs/reviews/phase-1a-review.md`.**
**Phase 1b (Windows desktop): implemented and tested on Windows (branch `phase-1b`). Architect-approved in review round 4 after three fix rounds (A1-A15 fixed, then A17 and A18 in a small follow-up; A16, MINOR, is open and goes with the Phase 3 allow-list decision); see `docs/reviews/phase-1b-review.md`. The owner's Notepad acceptance (`docs/plans/phase-1b-acceptance.md`) is not yet done.**

| Area | State |
|---|---|
| Package & tooling | `uv` project, Python 3.12, `src/ghost/` layout, ruff, pytest |
| Configuration | `ghost.config.Settings`: validated env/.env settings; API key stored as `SecretStr` |
| Logging | JSON lines on stderr with secret redaction (`ghost.log`) |
| Platform detection | OS, Linux session (Wayland/X11/tty/headless), WSL, monitors with physical pixels + DPI scale (`ghost.platform`) |
| Tool framework | `ghost.tools.base`: `RiskTier`, `FsPath`-typed path arguments, `WindowRef`/`ElementRef` desktop arguments, `Tool`, `ToolRegistry` (every args model must be a `ToolArgs`), `Observation`, `ToolContext`, cooperative `CancelToken` |
| Path scope | `ghost.security.paths.resolve_in_roots`: raw-string rejection (ADS, device names, UNC, 8.3, trailing dot), realpath (symlinks + junctions), then root comparison; protected project/data/credential locations |
| Policy | `ghost.security.policy.decide`: pure ALLOW / ASK / DENY. Resolves `FsPath`, `WindowRef` and `ElementRef` arguments; `Decision.paths` now holds the resolved path or the desktop target's identity line |
| Desktop policy | `ghost.security.desktop`: fixed deny list (terminals by name and by window class anywhere on an element's ancestor chain, the shell's address bar anywhere (also inside every Open/Save dialog), the Windows shell: Explorer/Start/Search, on-screen keyboards, remote-desktop/VM/VNC programs and launchers, system tools, credential UI, real browsers, VS Code and forks, Ghost's own process chain, password fields); a window that vanished is denied |
| Approval | `ghost.security.approval`: CLI y/N prompt, timeout/EOF/not-a-real-console = deny (`GetConsoleMode`, so the Windows `NUL` device is refused), approval bound to a hash of the resolved op list |
| Executor | `ghost.executor.Executor`: validate, policy, approve, audit-before-act, run, verify, audit; one audit row per call; never raises |
| Audit log | `ghost.storage.AuditLog`: SQLite `data/ghost.db`, redacted and size-capped args |
| Tools | `sys.info`, `fs.list_dir`, `fs.find_files`, `fs.file_info`, `fs.read_text`, `fs.make_dir`, `fs.move`, `fs.move_batch`; desktop: `desktop.screen_info`, `list_windows`, `ui_tree`, `screenshot` (R0/R1), `focus_window`, `invoke`, `click`, `set_value`, `type_text` (R2) |
| Desktop adapter | `ghost.tools.desktop`: `DesktopAdapter` protocol, `WindowsAdapter` (`uiautomation` + `mss` + ctypes; the only module importing them), `UnsupportedAdapter` for Linux/WSL/headless; chosen once from `PlatformInfo` |
| CLI | `ghost info [--json]`, `ghost tools`, `ghost run-tool <name> '<json>'`, `ghost audit [--limit N]` |
| Tests | 895 passed, 1 skipped (symlink creation not permitted on the dev machine) by default; `uv run pytest -m desktop`: 18 or 19 passed (the two-window focus test skips on some runs: Windows' foreground rules can refuse a focus change between two background windows from this shell). Windows 11, Python 3.12.12 |
| Can it act on the computer? | **Yes: files** inside `GHOST_ALLOWED_ROOTS` (no delete, overwrite or copy) **and the Windows desktop** through UI Automation elements (never raw coordinates), after approval and outside the deny list. No LLM or browser yet |
| Linux | Detection logic unit-tested with simulated environments; not yet run on the real Ubuntu machine. The Linux no-overwrite rename has a small check/use gap (see Known limitations in the Phase 1a plan) |

Phase 1b was exercised on the dev machine by the automated `-m desktop` suite against a Ghost-owned window (list, tree, set value, type, invoke, click, occlusion refusal, password redaction, window and monitor screenshots at the physical 1920×1080) and through `ghost run-tool desktop.screen_info` / `desktop.screenshot`. **Not yet verified:** the interactive prompt with a real console for desktop tools, and Notepad (owner's manual step).

Verified on the dev machine: `ghost info` reports Windows 11 (build 26300), one monitor at **1920×1080 physical, 125% scale**, and DPI awareness confirmed by `GetSystemMetrics` matching. Phase 1a was exercised through `ghost run-tool` without a terminal (denied, exit 3, audited); the interactive `y/N` prompt was **manually verified** by the owner on a real console (2026-12-17) on a scratch folder: `n`/Enter, Ctrl+C and the 120 s timeout all deny (exit 3); `y` moves and verifies (exit 0); every run appears in `ghost audit`. Piped `y` is refused before any prompt.

## Next step

**Phase 1b acceptance.** Merged into `main` at the owner's instruction **before** the manual Notepad acceptance, which is still to do: the owner runs `docs/plans/phase-1b-acceptance.md` from a real console and reports. A17 and A18 are fixed; A16 (older file pickers) is left to the allow-list decision. Before Phase 3 connects an LLM, or any batch desktop approval, the owner decides on an input **allow-list** of apps. Then **Phase 1c (GNOME/Wayland)** or **Phase 2 (browser)**; Phase 1c does not block the rest.

### Known limitations (Phase 1b)

- **A focus change during a chunk.** `type_text` re-checks focus between 32-character chunks, not between characters. If focus moves in the middle of a chunk, the rest of that chunk can land in the other window. `set_value` (no focus needed) is preferred whenever the element supports it.
- **Foreground restrictions.** `SetForegroundWindow` can be refused by Windows. `focus_window` then reports `verified: false` and `type_text` types nothing; there is no retry with tricks.
- **Elevated windows (UIPI).** Input from a normal process into an elevated window is blocked by Windows; their process name can't be read, so input is denied (fail closed) and reading still works. Ghost never runs elevated.
- **Full-screen and window screenshots** capture whatever is visible on that part of the screen, including denied apps overlapping it. They stay local; only the newest 50 are kept. Phase 5 adds consent before any upload.
- **Runtime ids** can change if an app rebuilds its UI; the ref then fails with "element not found" and `desktop.ui_tree` must be called again.
- **The approval binds the whole identity line** (window title, element name, id, rect, owner). A window that moves or renames itself between the prompt and the action is refused (`denied`), so apps whose title changes constantly need a retry.
- **`type_text`** types only Basic Multilingual Plane characters (no emoji), turns `\n` into the Enter key, refuses other control characters, and verifies with "the value ends with the text" (it assumes the caret was at the end). `invoke` and `click` report `verified: null` (D18).
- UWP frames (`ApplicationFrameHost`) are checked by the element's own process as well as the window's, but a window-level `focus_window` on a frame hosting a denied app can't see inside it (only a frame titled "Settings" is refused).
- The input deny list is **name- and class-based and can't be complete** (any program can be renamed; a terminal or launcher not on the list is not refused). It is a backstop for the approval prompt, not a replacement; an allow-list of apps for input is for the owner to decide before Phase 3. Ghost's own console is covered by the process-chain rule and the console window classes; there is no separate check by window handle.
- A window owned by another window (a dialog or popup) is not walked into by its owner's `ui_tree` and can't be addressed through the owner's element refs. `ui_tree` shows a stub in its place (`control_type: "Window"`, `owned_window: "w:<handle>"`, no name, value or children); call `ui_tree` on that `w:` ref. Untitled owned windows are therefore discoverable only through the stub.
- **The address bar is a shared shell component.** Every program's common Open/Save dialog hosts it, in that program's own process. The policy therefore checks each element's chain of ancestor class names (`ElementInfo.host_classes`: UI Automation class names from the top-level window down to the element) for `Address Band Root` and `Breadcrumb Parent` (and for console classes), not just the process. Other embedded shell components with the same capability, if any, are not covered until they are known.
- **A file dialog is a file browser inside an ordinary app (A13).** Its File name box, folder tree and file list reach every path the user can, around `GHOST_ALLOWED_ROOTS`. So input (focus, invoke, click, set_value, type_text) is denied in **any top-level window that contains a descendant window of class `SHELLDLL_DefView` or `Address Band Root`** (`WindowInfo.hosts_shell_browser`, found by one bounded `EnumChildWindows` scan; a window with more than 5000 descendants, a scan that errors and a window that vanished all count as a browser, so the check fails closed; the field is required on `WindowInfo`). The File name box is a sibling of the browser view, not inside it, which is why the check is on the window and not on the element's chain. Reading stays allowed. Consequence: Ghost cannot yet type a file name into a Save As dialog; file work goes through `fs.*`. A later phase may add a narrow exception (a name that passes the path scope). Ghost can't press Cancel in such a dialog either: if one of its clicks opens one, the owner has to close it. Not covered, so input there still gets an approval prompt and not a denial: Windows' two older pickers (the pre-Explorer `GetOpenFileName` dialog and `SHBrowseForFolder`, A16), and any custom file picker that doesn't embed those classes.
- On-screen keyboards, remote-desktop/VM/VNC viewers and Quick Settings/PowerToys Run/Command Palette are refused for input by name; that list is also incomplete by nature.
- File Explorer, Start and Search are off limits for input (they launch programs), so desktop tools cannot be used to drive file managers: use `fs.*`.
- `click` re-checks the target point just before the mouse event; a few milliseconds of gap remain.
- `ui_tree` and ref re-finding walk the live tree (bounded to 5000 nodes, depth 16) several times per call (policy twice, the tool's re-check, the adapter); on a very large UI this is slow.
- Reading a window (`ui_tree`, `screenshot` of a window) is not re-checked at run time against the policy-time identity (only R2 input is), because the gap is microseconds and the risk is only a reused window handle.

### Known limitations (Phase 1a)

- Linux: the no-overwrite rename checks `dst` then renames, so a race is possible (Windows `os.rename` is atomic). Linux is not yet a verification target.
- Hard links can't be detected; a hard link inside a root to a file outside it is readable.
- No undo command. The audit log keeps the `src -> dst` pairs needed to reverse a move by hand.
- A failed batch is not rolled back; it stops at the first failure.
- The 8.3 rule refuses any name containing `~<digit>`, and any `:` outside a drive letter is refused, so some legitimate names are rejected (conservative on purpose).
- A symlink given as a move source is resolved first, so the *target* moves, not the link. The approval prompt shows the resolved paths.
- OneDrive and other cloud-placeholder files and folders are reparse points, and `is_link_like` treats every reparse point as a link. On Windows 11, Documents, Desktop and Pictures are often OneDrive-redirected, so `fs.find_files` won't descend into placeholder folders and `fs.list_dir` shows such entries as type `link` with no size. A later refinement can look at `st_reparse_tag` and treat only symlink and mount-point tags as links.
- Tool names contain a dot (`fs.move`); OpenAI-style function names don't allow dots, so Phase 3 needs a name mapping.
- If the final audit update fails after a tool ran, it is logged as an error and the row stays `started`.
- (Fixed in Phase 1b: the `NUL` device used to count as a TTY; approvals now require a real console via `GetConsoleMode`.)

## Environment facts worth remembering

- Project lives at `C:\Users\shail\dev\ghost` (moved out of Downloads: see D9 in [DECISIONS.md](DECISIONS.md)).
- The dev laptop has an Intel Iris Xe and a 1920×1080 display at **125% scaling**, so DPI awareness matters for every coordinate.
- WSL2 Ubuntu is installed but is *not* a real desktop target; the Linux target is a separate native Ubuntu GNOME machine.
- Groq model status (checked 2026-12-17): `openai/gpt-oss-120b` Production; `qwen/qwen3.8-27b` **Preview**.

## Open questions

- The repo is on GitHub (`shailovesingh/ghost`). Add CI (Windows + Ubuntu matrix)?
- (Closed: `uiautomation`, decision D15.)

## Log

- **2026-12-17**: Repository assessed (it was empty apart from CLAUDE.md). Architecture and roadmap approved. Project moved to `dev/ghost`, git initialized, CLAUDE.md revised. Phase 0 implemented: 27/27 tests pass, lint clean.
- **2026-12-17**: Phase 1a implemented (tool framework, path scope, policy, approval, executor, audit log, seven fs tools, `run-tool`/`tools`/`audit` commands). 173 tests pass, 1 skipped; ruff clean. Decisions D11-D14 recorded. Awaiting review.
- **2026-12-17**: Phase 1a fix round 1 (architect findings A1-A9): moving an ancestor of a protected location is now denied (A1); control, bidi and other invisible characters are rejected in paths and escaped in the approval prompt (A2); registration rejects `FsPath`/nested models in shapes the policy cannot see (A3); `_measure` never follows links and honours cancel (A4); a `KeyboardInterrupt` still finishes the audit row (A5); a path denial inside a tool is audited as `denied` (A6); verifier crashes after a failed batch give `verified=False` (A8); unserialisable in-process args no longer escape (A9). 219 tests pass, 1 skipped.
- **2026-12-17**: Phase 1a fix round 2 (A3, A10): the registration guard is now an allow-list (field-level `FsPath`, scalars/`Literal`/`Enum` and list/Optional of those, `ToolArgs` and `list[ToolArgs]`); TypedDict, dataclass, NamedTuple, type aliases and anything else make `register()` raise. Executor-level tests added for `PathDenied` (denied) and `PathNotFound` (error) inside a tool, CLI exit codes, and a junction retargeted between batch items. 235 tests pass, 1 skipped.
- **2026-12-17**: Architect review round 3: **APPROVED**. Optional follow-ups (A11: require `ToolArgs` as the top-level args base; the review's Later list) carried to Phase 1b. Committed to branch `phase-1a`.
- **2026-12-17**: Owner manually verified the `y/N` approval prompt on a real console (deny, approve + verify, Ctrl+C, timeout, audit rows). Found: Windows `NUL` counts as a TTY for `isatty()` (still denies on EOF); carried to Phase 1b.
- **2026-12-17**: Phase 1b plan approved by the owner with D15-D19 (`uiautomation` + `mss`; elements not coordinates; fixed deny list; `verified: null` for invoke/click; agents may run `pytest -m desktop`).
- **2026-12-17**: Phase 1b implemented (round 1). Carry-overs from 1a done: A11 (`ToolArgs` required), real-console approvals (`GetConsoleMode`), every-argument-in-the-approval test. New: `ghost.tools.desktop` (protocol, Windows and unsupported adapters), nine `desktop.*` tools, `WindowRef`/`ElementRef` markers resolved by the policy, `security/desktop.py` deny list, re-check before acting, literal-text typing with focus checks, screenshot retention, `tests/helpers/target_window.py` and the opt-in `-m desktop` suite. 602 tests pass, 1 skipped by default; 14 pass, 1 skipped with `-m desktop`; ruff clean. Awaiting review and the owner's Notepad acceptance.
- **2026-12-17**: Phase 1b fix round 1 (architect findings A1-A8). A1: input to Explorer, Start and Search is denied (the Run-dialog special case is gone). A2: `ui_tree` and element re-finding no longer descend into other top-level (owned) windows. A3: terminal window classes plus more shell and editor names. A4: no pid-to-name cache. A5: `click` takes the checked point and re-checks it. A6: acceptance script corrected. A7/A8: the process name is quoted in the approval line; the "covered by" error names no element text. 768 tests pass, 1 skipped; `-m desktop` 15 pass, 1 skipped; ruff clean.
- **2026-12-17**: Phase 1b fix round 2 (architect findings A9-A12). A9: `ElementInfo.host_classes` (UIA class names from the top-level window to the element) and a policy rule that denies input when it contains `Address Band Root`, `Breadcrumb Parent` or a console class; live test with a Ghost-owned common Open dialog on an empty folder (address-bar elements denied before any prompt, File name box still allowed, nothing typed). A10: on-screen keyboards, remote desktop/VM/VNC programs, ShellHost, PowerToys Run and Command Palette denied for input. A11: `ui_tree` stubs for skipped owned windows. A12: the owned-popup live test asserts by pid. 855 tests pass, 1 skipped; `-m desktop` 16 pass, 1 skipped; ruff clean.
- **2026-12-18**: Phase 1b fix round 3 (architect findings A13-A15), **approved by the owner as an exception to the two-round limit**. A13 (blocker): input is denied in any window that hosts the shell file browser (`WindowInfo.hosts_shell_browser`; classes `SHELLDLL_DefView` / `Address Band Root`; whole-window scan, fail closed), so the File name box, folder tree and file list of Open/Save dialogs can no longer reach paths outside the roots; reading stays allowed. Live test now covers the Open and the Save dialog (`open_dialog.py` takes `open|save`): every part denied before any prompt. A14: live tests that expect a denial use an approver that says no. A15: `_ancestor_classes` raises if the walk does not reach the top-level window. 879 tests pass, 1 skipped; `-m desktop` 18 pass, 1 skipped; ruff clean.
- **2026-12-18**: Architect review round 4: **APPROVED** for Phase 1b as it stands (a human starts every call and approves every input step). New MINOR findings A16-A18 (A17 and A18 fixed next, see below; A16 stays open and is listed under Known limitations). Condition for Phase 3: decide the input allow-list first. Still to do: the owner's Notepad acceptance.
- **2026-12-18**: Phase 1b follow-up, A17 and A18 (owner-approved). A17: the file-browser scan now fails closed for real: an exception in the `EnumChildWindows` callback counts as a browser, so does a window that no longer exists after the scan, and `WindowInfo.hosts_shell_browser` is a required field (no default), so every adapter must answer it. A18: `_recheck` in `tools/desktop/tools.py` runs `check_target` again on what it finds at the moment of acting (`"<kind> is now denied: ..."`, status `denied`), because the identity line does not carry the file-browser flag, the class chain or the password flag. New tests: scan failure cases, the required field, and a parametrised executor test that switches each property on right after the `started` audit row (denied, no action, one audit row). 895 tests pass, 1 skipped; `-m desktop` 18-19 pass (focus test may skip); ruff clean. A16 is left to the allow-list decision.
- **2026-12-18**: Architect review round 5 (A17 and A18 only): **APPROVED**. Phases 1a and 1b merged into `main` by the orchestrator at the owner's instruction. The Phase 1b Notepad acceptance had not been done at that point and remains open.
