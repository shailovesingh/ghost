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

## Current state (updated 2026-12-17)

**Phase 0 (Foundation): done and committed (`8a29e5c`).**
**Phase 1a (secured filesystem tools): implemented and tested on Windows. Architect-approved in review round 3 after two fix rounds (findings A1-A10 fixed); see `docs/reviews/phase-1a-review.md`.**

| Area | State |
|---|---|
| Package & tooling | `uv` project, Python 3.12, `src/ghost/` layout, ruff, pytest |
| Configuration | `ghost.config.Settings`: validated env/.env settings; API key stored as `SecretStr` |
| Logging | JSON lines on stderr with secret redaction (`ghost.log`) |
| Platform detection | OS, Linux session (Wayland/X11/tty/headless), WSL, monitors with physical pixels + DPI scale (`ghost.platform`) |
| Tool framework | `ghost.tools.base`: `RiskTier`, `FsPath`-typed path arguments, `Tool`, `ToolRegistry`, `Observation`, `ToolContext`, cooperative `CancelToken` |
| Path scope | `ghost.security.paths.resolve_in_roots`: raw-string rejection (ADS, device names, UNC, 8.3, trailing dot), realpath (symlinks + junctions), then root comparison; protected project/data/credential locations |
| Policy | `ghost.security.policy.decide`: pure ALLOW / ASK / DENY |
| Approval | `ghost.security.approval`: CLI y/N prompt, timeout/EOF/non-TTY = deny, approval bound to a hash of the resolved op list |
| Executor | `ghost.executor.Executor`: validate, policy, approve, audit-before-act, run, verify, audit; one audit row per call; never raises |
| Audit log | `ghost.storage.AuditLog`: SQLite `data/ghost.db`, redacted and size-capped args |
| Tools | `sys.info`, `fs.list_dir`, `fs.find_files`, `fs.file_info`, `fs.read_text`, `fs.make_dir`, `fs.move`, `fs.move_batch` |
| CLI | `ghost info [--json]`, `ghost tools`, `ghost run-tool <name> '<json>'`, `ghost audit [--limit N]` |
| Tests | 235 passed, 1 skipped (symlink creation not permitted on the dev machine) on Windows 11 (Python 3.12.12) |
| Can it act on the computer? | **Yes, files only**, inside `GHOST_ALLOWED_ROOTS`. No delete, overwrite or copy. No LLM, desktop or browser yet |
| Linux | Detection logic unit-tested with simulated environments; not yet run on the real Ubuntu machine. The Linux no-overwrite rename has a small check/use gap (see Known limitations in the Phase 1a plan) |

Verified on the dev machine: `ghost info` reports Windows 11 (build 26300), one monitor at **1920×1080 physical, 125% scale**, and DPI awareness confirmed by `GetSystemMetrics` matching. Phase 1a was exercised through `ghost run-tool` without a terminal (denied, exit 3, audited); the interactive `y/N` prompt was **manually verified** by the owner on a real console (2026-12-17) on a scratch folder: `n`/Enter, Ctrl+C and the 120 s timeout all deny (exit 3); `y` moves and verifies (exit 0); every run appears in `ghost audit`. Piped `y` is refused before any prompt.

## Next step

**Phase 1b (Windows desktop)**: screen info, screenshots, UI Automation tree, window list/focus and input, behind a `DesktopAdapter`. A plan comes first.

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
- On Windows, Python reports the `NUL` device as a TTY, so stdin redirected from `NUL` reaches the prompt instead of being refused up front; it still denies on end-of-input. Phase 1b should check for a real console (e.g. `GetConsoleMode`) instead of `isatty()`.

## Environment facts worth remembering

- Project lives at `C:\Users\shail\dev\ghost` (moved out of Downloads: see D9 in [DECISIONS.md](DECISIONS.md)).
- The dev laptop has an Intel Iris Xe and a 1920×1080 display at **125% scaling**, so DPI awareness matters for every coordinate.
- WSL2 Ubuntu is installed but is *not* a real desktop target; the Linux target is a separate native Ubuntu GNOME machine.
- Groq model status (checked 2026-12-17): `openai/gpt-oss-120b` Production; `qwen/qwen3.8-27b` **Preview**.

## Open questions

- The repo is on GitHub (`shailovesingh/ghost`). Add CI (Windows + Ubuntu matrix)?
- In Phase 1b: `pywinauto` or `uiautomation` for Windows UI Automation (decided by a short spike).

## Log

- **2026-12-17**: Repository assessed (it was empty apart from CLAUDE.md). Architecture and roadmap approved. Project moved to `dev/ghost`, git initialized, CLAUDE.md revised. Phase 0 implemented: 27/27 tests pass, lint clean.
- **2026-12-17**: Phase 1a implemented (tool framework, path scope, policy, approval, executor, audit log, seven fs tools, `run-tool`/`tools`/`audit` commands). 173 tests pass, 1 skipped; ruff clean. Decisions D11-D14 recorded. Awaiting review.
- **2026-12-17**: Phase 1a fix round 1 (architect findings A1-A9): moving an ancestor of a protected location is now denied (A1); control, bidi and other invisible characters are rejected in paths and escaped in the approval prompt (A2); registration rejects `FsPath`/nested models in shapes the policy cannot see (A3); `_measure` never follows links and honours cancel (A4); a `KeyboardInterrupt` still finishes the audit row (A5); a path denial inside a tool is audited as `denied` (A6); verifier crashes after a failed batch give `verified=False` (A8); unserialisable in-process args no longer escape (A9). 219 tests pass, 1 skipped.
- **2026-12-17**: Phase 1a fix round 2 (A3, A10): the registration guard is now an allow-list (field-level `FsPath`, scalars/`Literal`/`Enum` and list/Optional of those, `ToolArgs` and `list[ToolArgs]`); TypedDict, dataclass, NamedTuple, type aliases and anything else make `register()` raise. Executor-level tests added for `PathDenied` (denied) and `PathNotFound` (error) inside a tool, CLI exit codes, and a junction retargeted between batch items. 235 tests pass, 1 skipped.
- **2026-12-17**: Architect review round 3: **APPROVED**. Optional follow-ups (A11: require `ToolArgs` as the top-level args base; the review's Later list) carried to Phase 1b. Committed to branch `phase-1a`.
- **2026-12-17**: Owner manually verified the `y/N` approval prompt on a real console (deny, approve + verify, Ctrl+C, timeout, audit rows). Found: Windows `NUL` counts as a TTY for `isatty()` (still denies on EOF); carried to Phase 1b.
