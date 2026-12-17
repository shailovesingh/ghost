# Architecture Decisions

Short decision records. Change a decision only by proposing it, getting approval and adding a new entry (don't rewrite history).

| # | Decision | Why | Date |
|---|---|---|---|
| D0 | **Windows-first.** Every phase is built and verified on Windows 11. Ubuntu GNOME (Wayland) is the second platform, designed for from day one and implemented in Phase 1c | The developer's primary machine; Windows UI Automation is the richest accessibility API for learning desktop agents | 2026-12-17 |
| D1 | The vision model (`qwen/qwen3.8-27b`, Groq **Preview**) is env-configured and used only through one `describe(screenshot, question)` function | Preview models can be removed at short notice; its predecessor `qwen3.6-27b` was shut down 2026-09-14 | 2026-12-17 |
| D2 | No LangChain by default. LangGraph only from Phase 4 | Extra abstraction layers hide the mechanics the project exists to teach | 2026-12-17 |
| D3 | LLM calls use the `openai` SDK with `base_url` pointed at Groq's OpenAI-compatible endpoint | Provider and model portability (Groq, Ollama, vLLM, OpenRouter) through env vars, with no custom abstraction layer | 2026-12-17 |
| D4 | CLI interface until Phase 6. FastAPI, WebSockets and React are postponed | A UI built while the engine is unstable gets rewritten | 2026-12-17 |
| D5 | Phase 6 "desktop companion" is reframed as a **local** API + UI on 127.0.0.1. A remote-backend ↔ local-executor split is deferred (Phase 9, if ever) | For a single-user personal agent the backend is local; a network hop only adds auth surface | 2026-12-17 |
| D6 | Phase 1 is split into 1a (files + security core), 1b (Windows desktop) and 1c (GNOME desktop) | 1a is the security foundation; GNOME is the hardest adapter and shouldn't block the rest | 2026-12-17 |
| D7 | GNOME/Wayland uses xdg-desktop-portal + AT-SPI + a GNOME Shell extension for windows, accepting consent dialogs | Wayland's restrictions are deliberate; workarounds (root ydotool, forcing X11) weaken the user's security | 2026-12-17 |
| D8 | Packaging: uv, `pyproject.toml` + `uv.lock`, `src/ghost/` layout, Python 3.12 (`>=3.11` supported) | Reproducible installs; Windows/Linux automation libraries lag on CPython 3.14 | 2026-12-17 |
| D9 | The project lives in `C:\Users\shail\dev\ghost`, not `Downloads` | The agent will be asked to organize Downloads; the parent `Downloads\CLAUDE.md` belonged to another project | 2026-12-17 |
| D10 | Executor + policy engine are the security boundary; the LLM is treated as an untrusted caller | Prompt injection via web pages/files cannot be prevented at the model level | 2026-12-17 |
| D11 | **Timeouts are cooperative**: tools check `ctx.cancel` and `ctx.deadline` between units of work (per entry, per batch item) | A thread with a timeout can't be killed safely, and reporting "timed out" while the move silently completes would be a lie | 2026-12-17 |
| D12 | **Audit before act**: for R2+ tools the `started` audit row is written before running; if it can't be written, the tool doesn't run | Best-effort logging allows unaudited mutations | 2026-12-17 |
| D13 | **Moves are same-volume only and never overwrite.** Cross-volume moves (copy, verify, remove source) come later | `shutil.move` moves *into* an existing directory and silently copies across volumes | 2026-12-17 |
| D14 | **Non-TTY stdin denies every approval; there is no `--yes` flag** | An auto-approve flag is one flag away from an agent approving itself | 2026-12-17 |

## Known risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | Prompt injection via web pages / files | Deterministic policy independent of the LLM; untrusted-content tagging; R3/R4 tiers |
| R2 | Groq rate limits (tokens per minute) | Backoff + retry in the LLM gateway; compact observations |
| R3 | Linux desktop can't be tested on the dev machine | CI on ubuntu-latest for shared logic; a manual script for GNOME |
| R4 | Accidental destructive actions | No delete in Phase 1; Recycle Bin/Trash-only deletes later; audit log enables undo |
| R5 | TOCTOU on paths (a symlink swapped between check and use) | Re-resolve immediately before the operation; OS sandboxing in Phase 8 |
