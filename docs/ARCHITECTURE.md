# Architecture

## System overview

```mermaid
flowchart TB
    U[User] --> IF["Interface<br/>CLI (Phase 0-5) → FastAPI+WS+React (Phase 6)"]
    IF --> AG["Agent loop<br/>(hand-rolled P3 → LangGraph P4)"]
    AG <--> LLM["LLM gateway<br/>OpenAI-compatible client → Groq"]
    AG <--> ST[("Agent state + checkpoints<br/>SQLite")]
    AG -->|"tool_name + raw JSON args"| EX

    subgraph TRUST["Trusted, deterministic code (the security boundary)"]
        EX["Executor<br/>single choke point"] --> VAL[Pydantic arg validation]
        VAL --> POL["Policy engine<br/>risk tier + path scope"]
        POL -->|needs approval| APR[Approval channel → human]
        POL -->|allow| RUN[Run tool with timeout + cancel token]
        RUN --> VER[Post-condition verification]
        VER --> AUD[("Audit log<br/>SQLite")]
    end

    RUN --> FS[Filesystem tools]
    RUN --> BR[Browser tools<br/>Playwright]
    RUN --> DT[Desktop tools]
    DT --> WIN["Windows adapter (primary, P1b)<br/>UIA + mss + SendInput"]
    DT -.-> GN["GNOME/Wayland adapter (P1c)<br/>xdg-portal + AT-SPI"]
    VER -->|Observation| AG
```

**The core idea:** the LLM is a *text-to-intent function*. It never touches the OS. It emits a structured request ("call `fs.move` with these args"). Everything inside the trusted box is plain Python that can be unit-tested without any LLM, and it must stay safe even if the model is manipulated.

## Component responsibilities

| Component | Owns | Does NOT own |
|---|---|---|
| Interface (CLI → API/UI) | Taking requests, showing progress, collecting approvals, Stop | Decision logic |
| Agent loop | Conversation/state, asking the LLM for the next step, routing, limits, deciding "done" | Validation, permissions, execution |
| LLM gateway | Calling the model, retries on 429/5xx, structured output parsing, token accounting | Knowing what tools do |
| Tool registry | `name → (description, Args model, risk tier, function)`; JSON schemas for the LLM | Permission decisions |
| Executor | The one way to run a tool: validate → policy → approve → run → verify → audit | Choosing which tool |
| Policy engine | Pure `(tool, args, context) → ALLOW / ASK / DENY` + reason | LLM calls (never) |
| Approval channel | Showing the exact operation to the human; timeout = deny | — |
| Tools | Doing one thing, returning a typed `Observation`, verifying post-conditions | Security policy |
| Platform adapters | Hiding Windows vs GNOME/Wayland differences behind one interface | — |
| Storage | SQLite: audit, tasks, checkpoints, memory. Files: screenshots | — |

## End-to-end execution flow

```mermaid
sequenceDiagram
    participant U as User
    participant A as Agent loop
    participant L as LLM (gpt-oss-120b)
    participant E as Executor
    participant P as Policy
    participant H as Human approval
    participant T as Tool

    U->>A: "Move all PDFs in Downloads to Documents/PDFs"
    A->>L: system prompt + task + tool schemas + history
    L-->>A: tool_call fs.find_files {root:"~/Downloads", pattern:"*.pdf"}
    A->>E: execute("fs.find_files", raw_json)
    E->>E: Pydantic validate (bad → error returned to LLM)
    E->>P: evaluate → ALLOW (read-only, inside allowed root)
    E->>T: run (timeout, cancel token)
    T-->>E: 12 paths
    E-->>A: Observation{ok, data, verified}
    A->>L: history + observation
    L-->>A: tool_call fs.move_batch [12 moves]
    A->>E: execute
    E->>P: evaluate → ASK (mutation, 12 items)
    E->>H: show exact list of 12 src→dst
    H-->>E: approve
    E->>T: run each move
    E->>E: verify: src gone, dst exists, size equal
    E-->>A: Observation{12 ok, verified}
    A->>L: history + observation
    L-->>A: finish{summary, evidence}
    A->>A: accept only if evidence references verified observations
    A-->>U: summary
```

### How tool calling works internally
The request to the model includes tool definitions: name, description and a JSON Schema generated from each tool's Pydantic `Args` model. The model is trained to reply either with text or with a `tool_calls` entry: a tool name plus a JSON string of arguments. **Nothing executes on the model side.** Our code validates those arguments, runs the tool through the executor and appends a `role: "tool"` message containing the result, then calls the model again. That loop *is* the agent. Tool-selection quality depends mostly on clear tool names and descriptions and on offering a small, relevant tool set.

### Failure handling: three levels
1. **Transient** (429/5xx, timeouts): retried with backoff inside the gateway or tool. The model never sees them.
2. **Bad call** (invalid args, path denied, not found): returned to the model as an observation, and it re-plans. Validation error text lets it self-repair.
3. **Stuck** (repeated failures, step/time/token limit): stop, report failure honestly and ask the user.

### Completion and cancellation
The model ends a task with `finish(summary, evidence)`. It is accepted only if the evidence refers to verified observations. A `CancelToken` is checked between steps and inside long tools (Ctrl+C now, a hotkey in Phase 4, a Stop button in Phase 6).

## Model strategy

| Role | Model (env var) | Notes |
|---|---|---|
| Reasoning + tool calling | `openai/gpt-oss-120b` (`GHOST_AGENT_MODEL`) | Groq Production. Text only |
| Vision | `qwen/qwen3.8-27b` (`GHOST_VISION_MODEL`) | Groq **Preview**; max 3 images/request |

Vision is a *tool* (`screen.describe`) that returns text to the reasoning model, so there is one decision-maker. For clicking, elements come from the accessibility tree (UIA / AT-SPI), and the vision model picks a numbered mark ("Set-of-Mark") instead of guessing raw pixel coordinates.

## Computer interaction by platform

| Capability | Windows 11 (primary, P1b) | Ubuntu GNOME / Wayland (P1c) |
|---|---|---|
| Files | `pathlib` / `shutil` | same |
| Browser | Playwright, dedicated profile | same |
| Screenshot | `mss` | xdg-desktop-portal Screenshot (consent dialog) |
| UI tree / actions | UI Automation | AT-SPI over D-Bus |
| Input | SendInput via the UIA library | RemoteDesktop portal |
| Windows list/focus | UIA / Win32 | GNOME Shell extension (no public Wayland API) |

## Security model

See the tier table in [CLAUDE.md](../CLAUDE.md#security-rules). Key mechanisms: allowed-roots path resolution, deterministic policy, batch approval bound to the exact op list, no shell tool, a dedicated browser profile, local-only screenshots by default, and an SQLite audit log for every executor call.
