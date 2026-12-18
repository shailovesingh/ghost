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
    A->>A: accept done only if the evidence is successful calls of this task that did not fail their check
    A-->>U: summary
```

### How tool calling works internally
The request to the model includes tool definitions: name, description and a JSON Schema generated from each tool's Pydantic `Args` model. The model is trained to reply either with text or with a `tool_calls` entry: a tool name plus a JSON string of arguments. **Nothing executes on the model side.** Our code validates those arguments, runs the tool through the executor and appends a `role: "tool"` message containing the result, then calls the model again. That loop *is* the agent. Tool-selection quality depends mostly on clear tool names and descriptions and on offering a small, relevant tool set.

### The loop as built (Phase 3)
`ghost do "<task>"` runs `agent/loop.py:run_task`. It is about 210 lines of plain Python:

```
messages = [system prompt, task]          # the prompt names the allowed folders
repeat:
    stop if cancelled / 15 model calls / 10 min (not counting approval waits) / 60,000 tokens
    shrink old tool results (and the arguments of their calls) if the request would pass ~5,000 tokens
    reply = llm.chat(messages, tools)       # tools = those offered + finish
    no tool call     -> remind once; the second time stop as "unfinished"
    finish(...)      -> done: accept only with audit ids of successful calls of this task that did not fail their check (none: accepted, labelled)
    tool call(s)     -> executor.execute(name, raw_json, caller="agent"), one at a time, in order
    answer every tool_call_id exactly once (skipped after a denial, a timeout or a cancel)
```

- **The caller changes the policy** (`security/policy.py`): R0 allow; R1 (file text, window contents) is *ask* for the agent, and the prompt says the content goes to the provider's host; desktop input needs the app in `GHOST_DESKTOP_APPS` for every caller, and desktop reads need it for the agent. A tool the loop did not offer is denied by the policy even if the model names it. Anything that is not clearly a person (`cli`, `test`) gets the agent's rules.
- **Stopping**: `Observation.denied_by` tells `policy`, `user` or `timeout`. A timeout (or no console) ends the task; asking again for an action the user denied ends it, and so do 3 denials in total; three identical calls, three failures in a row, or any limit ends it as *unfinished*. An unexpected exception inside the loop also ends it as *unfinished* with the record intact. The time limit is checked between model calls, so a slow request (the SDK's retries included) can overrun it. The loop only does bookkeeping: it grants nothing.
- **Honest completion**: after the model's summary Ghost prints its own record (every call with its status, `verified` and audit id, including denied and not-checked ones, and how many operations were approved). Ghost does not compare it with the model's summary: the summary is printed with a `  | ` marker beside it, and a note appears only when a `done` task had a failed or denied action.
- **The gateway** (`llm.py`) sends redacted messages to the configured `https` endpoint with the key from settings only; the SDK's retry handles 429, 5xx and connection errors and honours `retry-after`.

### Failure handling: three levels
1. **Transient** (429/5xx, timeouts): retried with backoff inside the gateway or tool. The model never sees them.
2. **Bad call** (invalid args, path denied, not found): returned to the model as an observation, and it re-plans. Validation error text lets it self-repair.
3. **Stuck** (repeated failures, step/time/token limit): stop, report failure honestly and ask the user.

### Completion and cancellation
The model ends a task with `finish(outcome, summary, evidence)` (a loop-level tool, not a registry tool). It is accepted only if the evidence cites audit ids of calls of this task that succeeded and did not fail their own verification (`verified: null` is accepted; `done` with no evidence is an answer only). A `CancelToken` is checked between steps and inside long tools (Ctrl+C now, a hotkey in Phase 4, a Stop button in Phase 6).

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
