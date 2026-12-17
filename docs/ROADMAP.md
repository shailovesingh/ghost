# Roadmap

Phases run in order. Each ends with tests executed on Windows (plus Ubuntu CI where relevant), docs updated and a review stop. Each phase gets its own detailed plan and approval before implementation.

| Phase | Objective | Key modules | New deps (why) | Security focus | Acceptance |
|---|---|---|---|---|---|
| **0 Foundation** ✅ done (2026-12-17, awaiting review) | Installable, configurable, observable skeleton | config, log, platform, CLI | `pydantic`, `pydantic-settings` (validated env config); dev: `pytest`, `ruff` | No secrets in logs; `.env` gitignored | `ghost info` correct on Windows; tests green |
| **1a Secured file tools** ✅ done, architect-approved (2026-12-17) | First real actions through the executor choke point | tools/base, tools/filesystem, security/*, executor, storage | none (stdlib `sqlite3`, `pathlib`) | Path scope; symlink/junction/ADS/8.3 tests; no-overwrite; audit | Traversal suite passes; every call audited; `ghost run-tool fs.move …` asks approval and verifies |
| **1b Windows desktop** | Screen info, screenshots, UIA element tree, window list/focus, basic input | tools/desktop/{__init__, windows} | `mss` (screenshots); `pywinauto` or `uiautomation` (chosen in a spike) | Per-monitor DPI awareness; coordinates validated against monitor bounds; input = R2; screenshots local | Screenshot == physical resolution; Notepad: find edit box via UIA, type, read back |
| **1c Linux desktop (GNOME/Wayland)** | Same adapter interface on Ubuntu GNOME. Any time after 1b; doesn't block 2–5 | tools/desktop/gnome_wayland | `dbus-fast` or `jeepney` (portal + AT-SPI); GNOME Shell extension for windows | Portal consent respected; no root-level input hacks | Provided script passes on the Ubuntu machine |
| **2 Browser** | Navigate, read, click, fill | tools/browser | `playwright` (DOM + accessibility snapshots, auto-wait) | Dedicated profile; untrusted-content wrapping; submit = R3 | Extract text; fill a local test form; submit requires approval |
| **3 LLM + tool calling** | Hand-rolled agent loop | llm, agent/loop | `openai` (OpenAI-compatible → Groq) | Model output treated as untrusted input | Probe confirms tool calling / JSON schema; "find PDFs in Downloads" end-to-end; invalid args self-repair |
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
`DesktopAdapter` protocol (`screen_info`, `screenshot`, `ui_tree`, `act_on_element`, `click`, `type_text`, `windows`) and a factory chosen once from `PlatformInfo`. Windows adapter: mss screenshots saved locally, a UIA element tree, window list/focus, input via the UIA library. Linux returns a clear "not supported until Phase 1c".

### Phase 1c: GNOME/Wayland desktop
xdg-desktop-portal Screenshot + RemoteDesktop (with restore tokens), AT-SPI tree and actions, a GNOME Shell extension for window listing/focus. Verified by the developer running a provided script on the Ubuntu machine.

### Phase 3 → 4: Why the hand-rolled loop comes first
Phase 3 builds the tool-calling loop in plain Python, so the mechanics are visible: send tool schemas, read `tool_calls`, execute via the executor, append the `tool` message, repeat. Phase 4 ports it to LangGraph to gain checkpoints (resume after crash), `interrupt()` (pause for approval) and streaming. You'll see exactly what the framework adds.
