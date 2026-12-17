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

**Phase 0 (Foundation): implemented and tested on Windows.** Awaiting your review before Phase 1a.

| Area | State |
|---|---|
| Package & tooling | `uv` project, Python 3.12, `src/ghost/` layout, ruff, pytest |
| Configuration | `ghost.config.Settings`: validated env/.env settings; API key stored as `SecretStr` |
| Logging | JSON lines on stderr with secret redaction (`ghost.log`) |
| Platform detection | OS, Linux session (Wayland/X11/tty/headless), WSL, monitors with physical pixels + DPI scale (`ghost.platform`) |
| CLI | `ghost info [--json]` |
| Tests | 27 tests, all passing on Windows 11 (Python 3.12.12) |
| Can it act on the computer? | **Not yet.** First real actions (secured file tools) arrive in Phase 1a |
| Linux | Detection logic unit-tested with simulated environments; not yet run on the real Ubuntu machine |

Verified on the dev machine: `ghost info` reports Windows 11 (build 26300), one monitor at **1920×1080 physical, 125% scale**, and DPI awareness confirmed by `GetSystemMetrics` matching.

## Next step

**Phase 1a: secured filesystem tools.** Tool/Observation models, the path-scope checker, the policy engine, the executor choke point, the SQLite audit log, the first file tools (list, find, info, read, mkdir, move, batch move) and `ghost run-tool`. A detailed plan will be presented for approval first.

## Environment facts worth remembering

- Project lives at `C:\Users\shail\dev\ghost` (moved out of Downloads: see D9 in [DECISIONS.md](DECISIONS.md)).
- The dev laptop has an Intel Iris Xe and a 1920×1080 display at **125% scaling**, so DPI awareness matters for every coordinate.
- WSL2 Ubuntu is installed but is *not* a real desktop target; the Linux target is a separate native Ubuntu GNOME machine.
- Groq model status (checked 2026-12-17): `openai/gpt-oss-120b` Production; `qwen/qwen3.8-27b` **Preview**.

## Open questions

- Will the repo be pushed to GitHub? If yes, add CI (Windows + Ubuntu matrix).
- In Phase 1b: `pywinauto` or `uiautomation` for Windows UI Automation (decided by a short spike).

## Log

- **2026-12-17**: Repository assessed (it was empty apart from CLAUDE.md). Architecture and roadmap approved. Project moved to `dev/ghost`, git initialized, CLAUDE.md revised. Phase 0 implemented: 27/27 tests pass, lint clean.
