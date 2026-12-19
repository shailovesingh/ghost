# Roadmap

Phases run in order, **except that Phase 3 was moved ahead of Phases 2 and 1c at the owner's request (D20)**: the first LLM phase therefore has no untrusted web pages to read and no web channel to send data out through. Phase 2 (browser) is done, architect-approved and verified by the owner (2026-12-19). Its follow-up (form buttons, XHTML pages) was merged the same day by the owner's decision with one finding open (A73), which was fixed and approved right after it. Each ends with tests executed on Windows (plus Ubuntu CI where relevant), docs updated and a review stop. Each phase gets its own detailed plan and approval before implementation.

| Phase | Objective | Key modules | New deps (why) | Security focus | Acceptance |
|---|---|---|---|---|---|
| **0 Foundation** ✅ done (2026-12-17, awaiting review) | Installable, configurable, observable skeleton | config, log, platform, CLI | `pydantic`, `pydantic-settings` (validated env config); dev: `pytest`, `ruff` | No secrets in logs; `.env` gitignored | `ghost info` correct on Windows; tests green |
| **1a Secured file tools** ✅ done, architect-approved (2026-12-17) | First real actions through the executor choke point | tools/base, tools/filesystem, security/*, executor, storage | none (stdlib `sqlite3`, `pathlib`) | Path scope; symlink/junction/ADS/8.3 tests; no-overwrite; audit | Traversal suite passes; every call audited; `ghost run-tool fs.move …` asks approval and verifies |
| **1b Windows desktop** ✅ architect-approved and merged (2026-12-18); owner's Notepad acceptance still to do | Screen info, screenshots, UIA element tree, window list/focus, element input (invoke, click, set value, type) | tools/desktop/{__init__, windows, unsupported, tools}, security/desktop | `uiautomation` (UI Automation, chosen over `pywinauto`, D15), `mss` (screenshots); both Windows-only | Per-monitor DPI awareness; elements not coordinates (D16); fixed deny list for terminals, system tools, real browsers (D17); input = R2; screenshots local | Screenshot == physical resolution; Notepad: find edit box via UIA, type, read back (automated on a Ghost-owned window; Notepad is the owner's manual step) |
| **1c Linux desktop (GNOME/Wayland)** | Same adapter interface on Ubuntu GNOME. Any time after 1b; doesn't block 2–5 | tools/desktop/gnome_wayland | `dbus-fast` or `jeepney` (portal + AT-SPI); GNOME Shell extension for windows | Portal consent respected; no root-level input hacks | Provided script passes on the Ubuntu machine |
| **2 Browser** ✅ done, architect-approved and verified by the owner with the real model (2026-12-19) | Navigate, read, follow links, fill, click, in Ghost's own Chromium with an empty profile | tools/browser/{__init__, session, proxy, tools, probe.js}, security/browser | `playwright>=1.66,<2` (drives Chromium, element references, page text) | Own empty profile per task (D26); approved sites (D27); all traffic through a filter proxy, public addresses only (D28); no web after a private read (D29); never fill passwords/cards (D30); off by default (D31) | Read `https://example.com`; follow a link; fill a public test form with the submit asked; a file read blocks the web; Ctrl+C closes everything (`docs/plans/phase-2-acceptance.md`) |
| **3 LLM + tool calling** ✅ done, architect-approved and verified by the owner with the real model (2026-12-18; runs before 2 and 1c, D20) | Hand-rolled agent loop | llm, agent/{loop, messages, check}, `ghost do`, `ghost llm-check` | `openai>=3.72,<4` (OpenAI-compatible → Groq) | Model output treated as untrusted input; caller-aware policy (agent reads asked, D21); desktop app allow-list (D22); `finish` cites evidence and Ghost prints its own record (D23); fixed limits (D24) | Probe confirms tool calling / JSON schema; "find PDFs in Downloads" end-to-end; invalid args self-repair. Owner's live run: `docs/plans/phase-3-acceptance.md` |
| **4 LangGraph** | Port loop to a graph: checkpoints, interrupts, limits | agent/graph, agent/state | `langgraph`, `langgraph-checkpoint-sqlite` | Approval via `interrupt()`; global Stop hotkey; step/token limits | Approve/deny resume; crash resumes from checkpoint; limits end tasks honestly |
| **5 Vision** | See the screen; ground actions (Set-of-Mark over the accessibility tree) | tools/desktop/perception | `Pillow` (resize, mark drawing) | Consent before cloud upload; window denylist; retention | "Explain my screen"; Set-of-Mark eval set passes threshold |
| **6 Local API + UI** | FastAPI + WebSocket + React UI | api/, frontend/ | `fastapi`, `uvicorn` | Bind 127.0.0.1 + per-launch token; Origin check | Chat, live steps, approve/deny, Stop from the UI |
| **7 Memory** | Task history, user-approved preferences | storage, agent | SQL + FTS5 first; vector store only if needed | Visible, deletable memory; no secrets | Preference recalled across sessions; delete removes it |
| **8 Hardening** | Auth, rate limits, sandboxing, observability | security, ops | as justified | Low-privilege executor process; prompt-injection red-team suite | Cross-platform test matrix green |
| **9 Advanced** | MCP, reusable skills, scheduling, replay, benchmarks | — | — | — | Out of scope until 0–8 are done |

## Phase details

### Phase 0: Foundation
Validated settings (`config.py`), JSON logging with secret redaction (`log.py`), OS/session/DPI detection (`platform.py`), `system_info()` (`tools/system.py`), `ghost info [--json]` CLI, tests, docs. Linux detection is unit-tested with faked environments.

### Phase 1a: Secured filesystem tools
- `Tool` / `Observation` models and a registry (`name → description, Args model, risk tier, function`).
- `security/paths.py: resolve_in_roots()`: expand `~`, `Path.resolve()`, check against allowed roots after resolution (case-insensitive on Windows); reject ADS, reserved names, UNC/`\\?\`, 8.3 short names; always exclude the project dir and credential locations.
- `security/policy.py`: pure `(tool, args, ctx) → ALLOW / ASK / DENY + reason`.
- `security/approval.py`: CLI approval prompt; deny on timeout.
- `executor.py`: validate → policy → approve → run (timeout, cancel token) → verify → audit.
- `storage.py`: SQLite audit table.
- Tools: `fs.list_dir`, `fs.find_files`, `fs.file_info`, `fs.read_text` (size cap), `fs.make_dir`, `fs.move`, `fs.move_batch` (batch approval bound to the op-list hash). No delete yet.
- `ghost run-tool <name> '<json>'` to drive tools manually through the full security path.

### Phase 1b: Windows desktop
`DesktopAdapter` protocol (monitors, windows, ui_tree, element, element_at, screenshot, focus, invoke, click, set_value, type_text, read_value) and a factory chosen once from `PlatformInfo`. Windows adapter: `mss` screenshots saved locally (newest 50 kept), a UIA element tree with references that survive a process restart, window list/focus, input through UIA patterns and literal-text typing with focus checks every 32 characters. `WindowRef`/`ElementRef` argument markers are resolved by the policy like `FsPath`, with a fixed deny list (`security/desktop.py`) and a re-check before acting. Linux returns a clear "needs Phase 1c" error. Also carried over from 1a: `ToolArgs` required for every tool (A11), a real-console check for approvals (`GetConsoleMode`), and a test that every argument shows in the approval text. Opt-in live tests: `uv run pytest -m desktop`.

### Phase 1c: GNOME/Wayland desktop
xdg-desktop-portal Screenshot + RemoteDesktop (with restore tokens), AT-SPI tree and actions, a GNOME Shell extension for window listing/focus. Verified by the developer running a provided script on the Ubuntu machine.

### Phase 3: LLM and the hand-written agent loop *(implemented 2026-12-18)*
`llm.py` (the only module that imports `openai`: settings-only key and URL, redaction, quiet SDK loggers, the SDK's retries), `agent/loop.py` (limits, repeat and denial handling, `finish` with evidence, Ghost's own action record), `agent/messages.py` (system prompt, `fs.move` offered as `fs__move`, results as labelled untrusted JSON, history trimming), `agent/check.py` (`ghost llm-check`). The policy gained the *caller*: for the agent, content reads are asked (the prompt names the provider host), desktop apps must be listed in `GHOST_DESKTOP_APPS` for input (everyone) and for reading (the agent), and only the tools the loop offers can be called at all. `Observation.denied_by`, discarding type-ahead before each prompt, and an unanswered prompt ending the task. Plan: `docs/plans/phase-3.md`.

### Phase 2: Browser *(done and verified by the owner, 2026-12-19)*
Five tools (`browser.open`, `follow_link`, `fill` R2; `read` R1; `click` R3) behind the same executor. `security/browser.py` (address, approved-site, field and prompt-identity rules), `tools/browser/proxy.py` (the filter), `session.py` (Playwright, the only importer), `probe.js` (element facts), `tools.py`. The executor holds a per-task `WebState` (session, approved sites, the private-read flag). Off by default (`GHOST_BROWSER`). Tests: fake session by default; `-m browser` runs a real headless Chromium on test-made pages. Details: `docs/plans/phase-2.md`, owner steps: `docs/plans/phase-2-acceptance.md`.

### Phase 3 → 4: Why the hand-rolled loop comes first
Phase 3 builds the tool-calling loop in plain Python, so the mechanics are visible: send tool schemas, read `tool_calls`, execute via the executor, append the `tool` message, repeat. Phase 4 ports it to LangGraph to gain checkpoints (resume after crash), `interrupt()` (pause for approval) and streaming. You'll see exactly what the framework adds.
